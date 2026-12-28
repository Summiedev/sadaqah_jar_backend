"""Rewrite the internal container Host header to the public host.

Uvicorn builds absolute URLs (trailing-slash redirects, OAuth callbacks, file
links) from the Host header. Inside Cloudflare Containers the request arrives
with ``Host: container``, so a 307 pointed clients at https://container/...,
which nothing outside the container can resolve. The Worker forwards the
public host as ``X-Forwarded-Host``; adopt it before routing so generated URLs
stay on api.sad-aqah.app.
"""

from starlette.types import ASGIApp, Receive, Scope, Send


class PublicHostMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            headers = list(scope.get("headers") or [])
            forwarded_host = next(
                (value for key, value in headers if key.lower() == b"x-forwarded-host"),
                None,
            )
            if forwarded_host:
                headers = [
                    (key, value)
                    for key, value in headers
                    if key.lower() != b"host"
                ]
                headers.append((b"host", forwarded_host))
                scope["headers"] = headers
        await self.app(scope, receive, send)
