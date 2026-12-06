"""One dashboard process with separate owner and forwardable visitor ports."""

import argparse
import asyncio
from contextlib import nullcontext
from pathlib import Path
import re
import signal
import socket

from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.exceptions import HTTPException

from traffic_api.studio_gateway import StudioGateway


GUEST_API = {
    ("POST", "/api/remote/redeem"),
    ("POST", "/api/remote/start"),
}
RUN_PATH = re.compile(
    r"/api/remote/runs/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:/(frame|chunk|lease|stop))?\Z"
)
ASSET_NAME = re.compile(r"[A-Za-z0-9_-]+\.(?:js|css|svg|woff2|png)\Z")
RETIRED_OWNER_PAGES = {"/prototype", "/prototype/"}
STUDIO_MARKER = '<meta name="al-ain-studio-gateway" content="1">'


def guest_api_allowed(method: str, path: str) -> bool:
    if (method, path) in GUEST_API:
        return True
    run = RUN_PATH.fullmatch(path)
    if run is None:
        return False
    return method == ("POST" if run.group(1) else "GET")


class DashboardIngress:
    def __init__(self, app, frontend_dist: Path, *, owner_port: int, guest_port: int,
                 studio_gateway: StudioGateway | None = None):
        self.app = app
        self.dist = frontend_dist.resolve(strict=True)
        self.index = self.dist / "index.html"
        if not self.index.is_file() or not (self.dist / "assets").is_dir():
            raise ValueError("Build the dashboard before starting it")
        self.owner_port = owner_port
        self.guest_port = guest_port
        self.guest_requests = 0
        self.studio_gateway = studio_gateway
        if studio_gateway is not None:
            head, end, body = self.index.read_text(encoding="utf-8").partition("</head>")
            if not end:
                raise ValueError("The built dashboard must have an HTML head")
            self.studio_index = head + STUDIO_MARKER + end + body

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        server = scope.get("server")
        client = scope.get("client")
        if not server or server[0] != "127.0.0.1" or not client or client[0] != "127.0.0.1":
            await PlainTextResponse("Not found", 404)(scope, receive, send)
            return
        port = server[1]
        headers = dict(scope["headers"])
        if port == self.owner_port:
            hosts = {f"127.0.0.1:{port}".encode(), f"localhost:{port}".encode()}
            if headers.get(b"host") not in hosts:
                await PlainTextResponse("Invalid owner address", 400)(scope, receive, send)
                return
        elif port != self.guest_port:
            await PlainTextResponse("Not found", 404)(scope, receive, send)
            return

        method, path = scope["method"], scope["path"]
        if port == self.guest_port:
            # Use transport metadata, never Host or proxy headers, to choose privilege.
            if b"%" in scope.get("raw_path", b"") or scope.get("query_string"):
                response = PlainTextResponse("Not found", 404)
            elif guest_api_allowed(method, path):
                if self.guest_requests >= 12:
                    response = PlainTextResponse("Visitor requests are busy", 503)
                else:
                    self.guest_requests += 1
                    deadline = asyncio.get_running_loop().time() + 15

                    async def limited_receive():
                        remaining = deadline - asyncio.get_running_loop().time()
                        try:
                            return await asyncio.wait_for(receive(), timeout=max(0, remaining))
                        except TimeoutError:
                            raise HTTPException(408, "Upload took too long") from None

                    try:
                        await self.app(scope, limited_receive, self.visitor_headers(send))
                    finally:
                        self.guest_requests -= 1
                    return
            elif method == "GET" and path == "/":
                response = RedirectResponse("/guest", 302, headers={"Cache-Control": "no-store"})
            else:
                response = self.frontend(method, path, pages={"/guest"})
            await response(scope, receive, self.visitor_headers(send))
            return

        if self.studio_gateway is not None:
            if method in {"GET", "HEAD"} and path in RETIRED_OWNER_PAGES:
                await RedirectResponse("/", 308, headers={"Cache-Control": "no-store"})(scope, receive, send)
                return
            if method == "GET" and path in {"/", "/recording-review"}:
                await HTMLResponse(self.studio_index, headers={
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": "frame-ancestors 'none'",
                })(scope, receive, send)
                return
            if self.studio_gateway.handles(path):
                await self.studio_gateway(scope, receive, send)
                return
        if method == "GET" and (path in {"/", "/guest"} or path.startswith("/assets/")):
            await self.frontend(method, path, pages={"/", "/guest"})(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def frontend(self, method: str, path: str, *, pages: set[str]):
        if method == "GET":
            if path in pages:
                return FileResponse(self.index, headers={"Cache-Control": "no-store"})
            if path.startswith("/assets/"):
                name = path.removeprefix("/assets/")
                if ASSET_NAME.fullmatch(name):
                    asset = self.dist / "assets" / name
                    if asset.is_file() and asset.resolve().parent == (self.dist / "assets").resolve():
                        return FileResponse(asset)
        return PlainTextResponse("Not found", 404)

    @staticmethod
    def visitor_headers(send):
        async def secured_send(message):
            if message["type"] == "http.response.start":
                headers = [(key, value) for key, value in message.get("headers", [])
                           if not key.lower().startswith(b"access-control-")]
                headers.extend([
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"permissions-policy", b"camera=(self), microphone=(), geolocation=()"),
                    (b"content-security-policy", b"default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"),
                ])
                message = {**message, "headers": headers}
            await send(message)
        return secured_send


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-port", type=int, default=8000)
    parser.add_argument("--guest-port", type=int, default=5180)
    args = parser.parse_args()
    if args.owner_port == args.guest_port or any(not 1024 <= port <= 65535
                                                for port in (args.owner_port, args.guest_port)):
        parser.error("Choose two distinct unprivileged ports")
    # Claim both addresses before starting the API or the persistence writer.
    with socket.socket() as owner, socket.socket() as guest:
        for listener, port in ((owner, args.owner_port), (guest, args.guest_port)):
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                listener.bind(("127.0.0.1", port))
            except OSError:
                parser.error(f"Port {port} is already in use. Stop the existing dashboard/API first.")
            listener.listen(64)

        from traffic_api.main import create_app
        from traffic_api.settings import settings

        if settings.analysis_device != "cpu":
            parser.error("The dashboard requires CPU analysis")
        root = Path(__file__).resolve().parents[3]
        ingress = DashboardIngress(create_app(enable_remote=True), root / "frontend" / "dist",
                                   owner_port=args.owner_port, guest_port=args.guest_port,
                                   studio_gateway=StudioGateway())
        print(f"Full dashboard: http://127.0.0.1:{args.owner_port}/", flush=True)
        print(f"Visitor ingress: http://127.0.0.1:{args.guest_port}/guest (forward only port {args.guest_port})", flush=True)
        if not asyncio.run(serve_dashboard(ingress, owner, guest)):
            raise SystemExit(1)


async def serve_dashboard(ingress, owner, guest, *, stop=None):
    """Isolate listener capacity while sharing application state and one lifespan."""
    import uvicorn

    class Listener(uvicorn.Server):
        def capture_signals(self):
            return nullcontext()

    common = dict(proxy_headers=False, access_log=False, timeout_keep_alive=5,
                  timeout_graceful_shutdown=20, ws="none")
    admin = Listener(uvicorn.Config(ingress, lifespan="on", limit_concurrency=16, **common))
    visitor = Listener(uvicorn.Config(ingress, lifespan="off", limit_concurrency=32, **common))
    manage_signals = stop is None
    stop = stop if stop is not None else asyncio.Event()
    old_handlers = {}
    if manage_signals:
        loop = asyncio.get_running_loop()
        for item in filter(None, (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None))):
            old_handlers[item] = signal.signal(item, lambda *_: loop.call_soon_threadsafe(stop.set))
    admin_task = asyncio.create_task(admin.serve(sockets=[owner]))
    stop_task = asyncio.create_task(stop.wait())
    visitor_task = None
    try:
        while not (admin.started or admin_task.done() or stop.is_set()):
            await asyncio.sleep(.025)
        if not admin.started or stop.is_set():
            return False
        visitor_task = asyncio.create_task(visitor.serve(sockets=[guest]))
        await asyncio.wait((admin_task, visitor_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
        return admin.started and visitor.started
    finally:
        try:
            if visitor_task is not None:
                visitor.should_exit = True
                await visitor_task
        finally:
            admin.should_exit = True
            stop_task.cancel()
            for item, handler in old_handlers.items():
                signal.signal(item, handler)
            await admin_task


if __name__ == "__main__":
    main()
