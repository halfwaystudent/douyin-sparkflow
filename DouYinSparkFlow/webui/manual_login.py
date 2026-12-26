"""Optional HTTPS listener for the lease-bound manual login page."""

import os
import socket
from contextlib import ExitStack

from starlette.responses import Response


MANUAL_GET = {
    "/manual-login", "/static/app.css", "/static/login-interaction.js", "/static/manual-login.js",
}
MANUAL_POST = {
    "/login-desktop/interaction/screen", "/login-desktop/interaction/action",
    "/login-desktop/interaction/status", "/login-desktop/heartbeat", "/login-desktop/release",
}


class ManualPortBoundary:
    def __init__(self, app, port):
        self.app = app
        self.port = port

    async def __call__(self, scope, receive, send):
        # Use the actual listening socket. Host and forwarded headers cannot
        # expand the routes available on this port.
        if scope["type"] in {"http", "websocket"} and (scope.get("server") or (None, None))[1] == self.port:
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 4403})
            method, path = scope["method"], scope["path"]
            if method == "HEAD" and path == "/manual-ready":
                return await Response(status_code=204, headers={"Cache-Control": "no-store"})(scope, receive, send)
            if not ((method == "GET" and path in MANUAL_GET) or (method == "POST" and path in MANUAL_POST)):
                return await Response(status_code=404)(scope, receive, send)
        return await self.app(scope, receive, send)


def serve_https(*, console_port, manual_port, keyfile, certfile):
    """One event loop and app instance keep leases and startup jobs shared."""
    import uvicorn

    if not 0 < manual_port < 65536 or manual_port == console_port:
        raise ValueError("Invalid manual login port")
    os.environ["SPARKFLOW_MANUAL_PORT"] = str(manual_port)
    os.environ["SPARKFLOW_CONSOLE_PORT"] = str(console_port)
    config = uvicorn.Config("webui.app:app", host="0.0.0.0", port=console_port, proxy_headers=False,
                            access_log=False, ssl_keyfile=keyfile, ssl_certfile=certfile)
    with ExitStack() as stack:
        sockets = []
        for port in (console_port, manual_port):
            sock = stack.enter_context(socket.socket())
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", port))
            sockets.append(sock)
        uvicorn.Server(config).run(sockets=sockets)
