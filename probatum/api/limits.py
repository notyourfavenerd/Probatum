"""Reject oversized request bodies before the app buffers or parses them.

FastAPI reads a body before it authenticates the caller, so without this limit an
anonymous request can exhaust the server's memory or disk.
"""
import re

from starlette.responses import JSONResponse

MB = 1024 * 1024
DEFAULT_LIMIT = 1 * MB
# (path, limit) for the few routes that legitimately take more. Each is a little
# above what the route itself accepts, so the route still reports its own errors.
ROUTE_LIMITS = (
    (re.compile(r"/tasks/[^/]+/context/(upload|pdf|pdf/ocr)"), 21 * MB),
    (re.compile(r"/projects/[^/]+/sources/(upload|pdf)"), 21 * MB),
    (re.compile(r"/tasks/[^/]+/context/files"), 13 * MB),   # 2,000,000 characters, JSON-escaped
    (re.compile(r"/projects/[^/]+/sources"), 3 * MB),       # 200,000 characters, JSON-escaped
)


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = next((size for path, size in ROUTE_LIMITS if path.fullmatch(scope["path"])), DEFAULT_LIMIT)
        too_large = JSONResponse({"error": "request body is too large"}, 413)
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            return await too_large(scope, receive, send)
        received, exceeded, started = 0, False, False

        # A chunked request declares no length, so count the bytes as they arrive.
        async def limited_receive():
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):
            nonlocal started
            if exceeded and not started:
                return  # drop the app's own reply to the cut-off body
            started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not exceeded or started:
                raise
        if exceeded and not started:
            await too_large(scope, receive, send)
