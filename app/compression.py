"""gzip for JSON responses, never for chat.

The nginx config in this repo has no gzip settings, and nginx's own default compresses
text/html only. If the live nginx is ever set to gzip proxied JSON, it leaves a response that
already has a Content-Encoding alone, so the two cannot double up.
"""

from starlette.middleware.gzip import GZipMiddleware
from starlette.types import Receive, Scope, Send

MINIMUM_SIZE = 1024  # below one packet there is nothing to gain
LEVEL = 5  # most of the saving at a fraction of level 9's CPU time


class JsonGZipMiddleware(GZipMiddleware):
    """GZipMiddleware that leaves chat routes alone: a compressor holds back streamed text until
    it has a block to send. (Starlette itself already skips text/event-stream.)"""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].rstrip("/").endswith("/chat"):
            await self.app(scope, receive, send)
        else:
            await super().__call__(scope, receive, send)
