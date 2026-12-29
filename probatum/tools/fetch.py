"""Bounded public-web page retrieval with SSRF and redirect protections.

Hostnames are resolved once per hop and the socket connects to one of the
validated public IPs, avoiding a second uncontrolled DNS resolution between
validation and connection. HTTPS retains the original host for certificate
verification and SNI.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import urllib.parse
from html.parser import HTMLParser
from typing import Callable


class FetchError(RuntimeError):
    pass


class _TextExtractor(HTMLParser):
    BLOCKED = {"script", "style", "noscript", "svg", "canvas", "nav", "footer", "header"}
    BLOCKS = {"p", "div", "section", "article", "main", "h1", "h2", "h3", "h4", "li", "br", "tr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.blocked = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCKED:
            self.blocked += 1
        elif not self.blocked and tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCKED and self.blocked:
            self.blocked -= 1
        elif not self.blocked and tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.blocked and data.strip():
            self.parts.append(data.strip())

    def text(self) -> str:
        return "\n".join(" ".join(x.split()) for x in self.parts if x.strip())[:500_000]


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, pinned_ip: str, port: int, timeout: int):
        super().__init__(host, port=port, timeout=timeout)
        self.pinned_ip = pinned_ip

    def connect(self):
        self.sock = socket.create_connection((self.pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, pinned_ip: str, port: int, timeout: int):
        super().__init__(host, port=port, timeout=timeout, context=ssl.create_default_context())
        self.pinned_ip = pinned_ip

    def connect(self):
        raw = socket.create_connection((self.pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


class _PinnedResponse:
    def __init__(self, connection, response, url: str):
        self.connection, self.response, self.url = connection, response, url
        self.headers = response.headers
        self.status = response.status

    def __enter__(self): return self
    def __exit__(self, *args): self.close(); return False
    def read(self, size=-1): return self.response.read(size)
    def geturl(self): return self.url
    def close(self):
        try: self.response.close()
        finally: self.connection.close()


class SafeWebFetcher:
    def __init__(self, *, timeout: int = 20, max_bytes: int = 1_000_000,
                 max_redirects: int = 3, opener=None,
                 resolver: Callable = socket.getaddrinfo):
        self.timeout, self.max_bytes, self.max_redirects = timeout, max_bytes, max_redirects
        self.opener, self.resolver = opener, resolver

    def _validate_url(self, url: str) -> tuple[str, list[str]]:
        try:
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise FetchError("only absolute HTTP(S) URLs are supported")
            if parsed.username or parsed.password:
                raise FetchError("URLs containing credentials are not permitted")
            allowed_port = 443 if parsed.scheme == "https" else 80
            if parsed.port not in (None, allowed_port):
                raise FetchError("non-standard URL ports are not permitted")
            host = parsed.hostname.rstrip(".").lower()
            if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost") or host.endswith(".local"):
                raise FetchError("local network destinations are not permitted")
            try:
                literal = ipaddress.ip_address(host)
                resolved = [str(literal)]
            except ValueError:
                rows = self.resolver(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
                resolved = [str(ipaddress.ip_address(row[4][0].split("%", 1)[0])) for row in rows]
            if not resolved:
                raise FetchError("URL host did not resolve")
            for address in resolved:
                if not ipaddress.ip_address(address).is_global:
                    raise FetchError("private, loopback, link-local or reserved network destinations are not permitted")
            normalized = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))
            return normalized, resolved
        except FetchError:
            raise
        except (ValueError, OSError, socket.gaierror) as exc:
            raise FetchError("URL is invalid or its public host could not be verified") from exc

    def _open_pinned(self, url: str, addresses: list[str]):
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        host = parsed.hostname
        connection_cls = _PinnedHTTPSConnection if parsed.scheme == "https" else _PinnedHTTPConnection
        connection = connection_cls(host, addresses[0], port, self.timeout)
        path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        try:
            connection.request("GET", path, headers={
                "Host": parsed.netloc, "User-Agent": "Probatum-ReadOnly-Fetch/0.19",
                "Accept": "text/html,text/plain,application/xhtml+xml;q=0.9",
                "Accept-Encoding": "identity", "Connection": "close"})
            response = connection.getresponse()
            return _PinnedResponse(connection, response, url)
        except Exception:
            connection.close()
            raise

    def __call__(self, inputs: dict) -> dict:
        url, addresses = self._validate_url(str(inputs.get("url", "")))
        for _ in range(self.max_redirects + 1):
            try:
                response = self.opener.open(url, timeout=self.timeout) if self.opener else self._open_pinned(url, addresses)
            except (OSError, http.client.HTTPException) as exc:
                raise FetchError("public page retrieval failed due to a network error") from exc
            with response:
                status = getattr(response, "status", 200)
                if status in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location")
                    if not location:
                        raise FetchError("redirect response has no Location")
                    url, addresses = self._validate_url(urllib.parse.urljoin(url, location))
                    continue
                if status < 200 or status >= 300:
                    raise FetchError(f"public page retrieval failed with HTTP {status}")
                final_url, _final_addresses = self._validate_url(response.geturl())
                content_type = response.headers.get_content_type().lower()
                if content_type not in {"text/html", "text/plain", "application/xhtml+xml"}:
                    raise FetchError(f"unsupported page content type: {content_type}")
                raw = response.read(self.max_bytes + 1)
                if len(raw) > self.max_bytes:
                    raise FetchError("public page exceeded the configured response size limit")
                charset = response.headers.get_content_charset() or "utf-8"
                try:
                    source_text = raw.decode(charset, errors="replace")
                except LookupError:
                    source_text = raw.decode("utf-8", errors="replace")
            if content_type == "text/plain":
                text = "\n".join(line.strip() for line in source_text.splitlines() if line.strip())
            else:
                parser = _TextExtractor()
                parser.feed(source_text)
                text = parser.text()
            if not text.strip():
                raise FetchError("retrieved page contained no readable text")
            return {"url": final_url, "text": text[:500_000], "content_type": content_type,
                    "bytes_read": len(raw), "full": True}
        raise FetchError("public page exceeded the redirect limit")
