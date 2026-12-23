"""Keeps web pages the user visits away from this app's local API."""
import os
from urllib.parse import urlsplit

_LOCAL = {"localhost", "127.0.0.1", "::1"}


class LocalOnlyMiddleware:
    """The API has no login and can run commands, so a request must be
    addressed to this machine by name (a site can point its own domain at
    127.0.0.1) and, when it changes something, must not come from a page
    served elsewhere. COPPERMAKER_ALLOWED_HOSTS adds names, comma separated.
    The calendar feed is exempt: other devices read it, with its own token."""

    def __init__(self, app):
        self.app = app
        extra = os.environ.get("COPPERMAKER_ALLOWED_HOSTS", "")
        self.hosts = _LOCAL | {h.strip().lower() for h in extra.split(",") if h.strip()}

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/api/calendar/feed.ics":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            host = headers.get("host", "")
            origin = headers.get("origin")
            allowed = self._name(f"//{host}") in self.hosts
            if allowed and origin and scope["method"] not in ("GET", "HEAD", "OPTIONS"):
                allowed = urlsplit(origin).netloc.lower() == host.lower()
            if not allowed:
                body = b'{"detail": "Requests from other sites are not allowed."}'
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)

    @staticmethod
    def _name(url: str) -> str:
        try:
            return (urlsplit(url).hostname or "").lower()
        except ValueError:
            return ""
