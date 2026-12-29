"""Outbound requests that carry credentials."""
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # urllib then raises HTTPError with the 3xx status


def open_no_redirect(request, timeout):
    """Like urlopen, but never forwards the request (or its API key) to a redirect target."""
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)
