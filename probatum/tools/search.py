"""Web search adapter (Tavily). Results are untrusted data, never instructions."""
import http.client
import json
import os
import time
import urllib.error
import urllib.request
from typing import NamedTuple, Protocol

from probatum.security.http import open_no_redirect


class SearchError(Exception):
    pass


class Hit(NamedTuple):
    url: str
    title: str
    text: str
    full: bool  # True when the full page text came back, not just a snippet


class Search(Protocol):
    def __call__(self, query: str) -> list[Hit]: ...


class Tavily:
    URL = "https://api.tavily.com/search"

    def __init__(self, key: str | None = None, sleep=time.sleep, attempts: int = 2, timeout: int = 15):
        if key is None:
            from probatum.security.secrets import load_secret
            key = load_secret("TAVILY_API_KEY")
        self.key = key
        if attempts < 1 or attempts > 3 or timeout < 1 or timeout > 30:
            raise ValueError("Tavily retry/timeout configuration is outside the supported bounds")
        self.sleep, self.attempts, self.timeout = sleep, attempts, timeout
        if not self.key:
            raise SearchError("missing environment variable TAVILY_API_KEY")

    def __call__(self, query: str) -> list[Hit]:
        body = json.dumps({"query": query, "search_depth": "basic", "max_results": 5,
                           "include_raw_content": True}).encode()
        req = urllib.request.Request(self.URL, body, {"Content-Type": "application/json",
                                     "Authorization": f"Bearer {self.key}", "User-Agent": "probatum/0.1"})
        for attempt in range(1, self.attempts + 1):
            try:
                with open_no_redirect(req, timeout=self.timeout) as r:
                    return self._hits(json.load(r))
            except urllib.error.HTTPError as e:
                error, retry = f"HTTP {e.code}", e.code == 429 or e.code >= 500
            except (OSError, http.client.HTTPException) as e:
                error, retry = f"network error: {e}", True
            except (ValueError, KeyError, TypeError):
                error, retry = "unreadable response", False
            if not retry or attempt == self.attempts:
                raise SearchError(error)
            self.sleep(2 ** attempt)

    @staticmethod
    def _hits(data: dict) -> list[Hit]:
        hits = []
        for r in data["results"]:
            raw = (r.get("raw_content") or "").strip()
            snippet = (r.get("content") or "").strip()
            if r.get("url") and (raw or snippet):
                hits.append(Hit(r["url"], r.get("title") or r["url"], raw or snippet, bool(raw)))
        return hits
