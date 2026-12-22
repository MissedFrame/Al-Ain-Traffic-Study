"""One dashboard process with separate owner and forwardable visitor ports."""

import argparse
import asyncio
from contextlib import ExitStack, nullcontext
from pathlib import Path
import re
import signal
import socket

from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from traffic_api.studio_gateway import PRIVATE_PORT, StudioGateway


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
LOCAL_OPERATIONS_MARKER = '<meta name="al-ain-local-operations" content="1">'


def guest_api_allowed(method: str, path: str) -> bool:
    if (method, path) in GUEST_API:
        return True
    run = RUN_PATH.fullmatch(path)
    if run is None:
        return False
    return method == ("POST" if run.group(1) else "GET")


class DashboardIngress:
    def __init__(self, app, frontend_dist: Path, *, owner_port: int, guest_port: int,
                 studio_gateway: StudioGateway | None = None, local_operations: bool = False):
        self.app = app
        self.dist = frontend_dist.resolve(strict=True)
        self.index = self.dist / "index.html"
        if not self.index.is_file() or not (self.dist / "assets").is_dir():
            raise ValueError("Build the dashboard before starting it")
        self.owner_port = owner_port
        self.guest_port = guest_port
        self.guest_requests = 0
        self.studio_gateway = studio_gateway
        self.owner_index = None
        if studio_gateway is not None or local_operations:
            head, end, body = self.index.read_text(encoding="utf-8").partition("</head>")
            if not end:
                raise ValueError("The built dashboard must have an HTML head")
            marker = STUDIO_MARKER if studio_gateway is not None else LOCAL_OPERATIONS_MARKER
            self.owner_index = head + marker + end + body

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

        if self.owner_index is not None:
            if method in {"GET", "HEAD"} and path in RETIRED_OWNER_PAGES:
                await RedirectResponse("/", 308, headers={"Cache-Control": "no-store"})(scope, receive, send)
                return
            if method == "GET" and path in {"/", "/recording-review"}:
                await HTMLResponse(self.owner_index, headers={
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": "frame-ancestors 'none'",
                })(scope, receive, send)
                return
        if self.studio_gateway is not None and self.studio_gateway.handles(path):
            comparisons = getattr(getattr(self.app, 'state', None), 'comparisons', None)
            if (comparisons is not None and method == 'POST'
                    and path in ('/api/prototype/runs', '/api/prototype/live-runs')):
                if not await run_in_threadpool(comparisons.begin_studio_start):
                    await JSONResponse({'detail':'Stop the vehicle comparison before starting analysis.'},
                                       status_code=409)(scope, receive, send)
                    return
                try:
                    await self.studio_gateway(scope, receive, send)
                finally:
                    comparisons.end_studio_start()
            else:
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
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--local-operations", action="store_true", help="Serve Live operations without Studio")
    mode.add_argument("--local-studio", action="store_true", help="Use the source checkout's separate Review Studio database")
    args = parser.parse_args()
    if args.owner_port == args.guest_port or any(not 1024 <= port <= 65535
                                                for port in (args.owner_port, args.guest_port)):
        parser.error("Choose two distinct unprivileged ports")
    # Claim both addresses before starting the API or the persistence writer.
    with ExitStack() as stack:
        owner, guest = (stack.enter_context(socket.socket()) for _ in range(2))
        studio_socket = stack.enter_context(socket.socket()) if args.local_studio else None
        listeners = [(owner, args.owner_port), (guest, args.guest_port)]
        if studio_socket is not None:
            listeners.append((studio_socket, PRIVATE_PORT))
        for listener, port in listeners:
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
        studio = None
        if studio_socket is not None:
            from traffic_api.local_studio import create_local_studio, studio_database
            stack.enter_context(studio_database(root))
            studio = (create_local_studio(root), studio_socket)
            print("Local Review Studio uses the separate database in data/studio.", flush=True)
        ingress = DashboardIngress(create_app(enable_remote=True), root / "frontend" / "dist",
                                   owner_port=args.owner_port, guest_port=args.guest_port,
                                   studio_gateway=None if args.local_operations else StudioGateway(),
                                   local_operations=args.local_operations)
        print(f"Full dashboard: http://127.0.0.1:{args.owner_port}/", flush=True)
        print(f"Visitor ingress: http://127.0.0.1:{args.guest_port}/guest (forward only port {args.guest_port})", flush=True)
        if not asyncio.run(serve_dashboard(ingress, owner, guest, studio=studio)):
            raise SystemExit(1)


async def serve_dashboard(ingress, owner, guest, *, stop=None, studio=None):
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
    stop_task = asyncio.create_task(stop.wait())
    server_tasks = []
    try:
        if studio is not None:
            studio_app, studio_socket = studio
            studio_server = Listener(uvicorn.Config(studio_app, lifespan="on", **common))
            studio_task = asyncio.create_task(studio_server.serve(sockets=[studio_socket]))
            server_tasks.append((studio_server, studio_task))
            while not (studio_server.started or studio_task.done() or stop.is_set()):
                await asyncio.sleep(.025)
            if not studio_server.started or stop.is_set():
                return False
        admin_task = asyncio.create_task(admin.serve(sockets=[owner]))
        server_tasks.append((admin, admin_task))
        while not (admin.started or admin_task.done() or stop.is_set()):
            await asyncio.sleep(.025)
        if not admin.started or stop.is_set():
            return False
        visitor_task = asyncio.create_task(visitor.serve(sockets=[guest]))
        server_tasks.append((visitor, visitor_task))
        done, _ = await asyncio.wait([stop_task, *(task for _, task in server_tasks)],
                                     return_when=asyncio.FIRST_COMPLETED)
        return stop_task in done and admin.started and visitor.started
    finally:
        try:
            for server, task in reversed(server_tasks):
                server.should_exit = True
                await task
        finally:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
            for item, handler in old_handlers.items():
                signal.signal(item, handler)


if __name__ == "__main__":
    main()
