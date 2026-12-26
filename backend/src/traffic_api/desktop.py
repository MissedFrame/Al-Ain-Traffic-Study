"""Single-use Windows field workspace. Recording has an independent lifetime."""
from contextlib import contextmanager
import asyncio
import hashlib
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import threading
import time

from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse
import uvicorn

from .field_api import field_router
from .remote_dashboard_server import DashboardIngress

ROOT = Path(__file__).resolve().parents[3]
BUILD = ROOT / "output/desktop"
BINARY = BUILD / "Operator/AlAin.Operator.exe"
RECORDER = BUILD / "Recorder/AlAin.Recorder.exe"
DATA = (ROOT.parent.parent if (ROOT / ".workstation").is_file() and ROOT.parent.name == "versions" else ROOT) / "data"
STATE = DATA / "desktop"
PAGES = {b"workspace=" + page for page in (b"field", b"wall", b"review", b"projects", b"access")}


def _control(request: Request):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "Camera controls require application/json")


class DesktopIngress:
    """One disposable loopback origin. No forwarded visitor or global owner ports."""

    def __init__(self, home, dist, port, token, *, state_dir=None, select=None, return_home=None):
        from .desktop_access import AccessMiddleware, DesktopAccess
        from .desktop_import import import_router
        from .desktop_projects import project_router
        from .desktop_review import review_router
        from .tmc_api import tmc_router
        from .tmc_delivery import campaign_router
        from .desktop_tests_library import TestRunRoutes, catalog

        # Tests and demos use a private state root. The actual launcher always
        # supplies the same workstation location, including when opening a project.
        state_dir = state_dir or home / ".desktop-state"
        access = DesktopAccess(state_dir, home)
        self.host = f"127.0.0.1:{port}".encode("ascii")
        self.origin = b"http://" + self.host
        self.token = token.encode("ascii")
        self.proof = hashlib.sha256(self.token).hexdigest()
        api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        # The outer gate checks every route, including media and static files.
        api.include_router(field_router(home, lambda: None, _control))
        api.include_router(review_router(home))
        api.include_router(tmc_router(home, access))
        api.include_router(campaign_router(home, access))
        api.include_router(import_router(home, state_dir / "imports", _control, select=select))
        api.include_router(project_router(home, state_dir / "projects", _control, select=select))
        api.include_router(access.router())
        imported = home.parent == state_dir / "imports" or (home / "import.json").is_file()
        api.add_middleware(AccessMiddleware, access=access, imported=imported)

        library = state_dir / "test-runs"
        api.add_middleware(TestRunRoutes, root=library, access=access, control=_control)

        @api.get("/api/desktop/test-runs")
        def test_runs():
            return catalog(library)

        @api.post("/api/desktop/workspace/home", dependencies=[Depends(_control)])
        def opening_workspace():
            # The launcher, never the browser, chooses this directory.
            if return_home is None:
                raise HTTPException(409, "Already at the opening workspace.")
            try:
                return_home()
            except (ValueError, OSError, RuntimeError, sqlite3.Error):
                raise HTTPException(409, "Could not return to the opening workspace.") from None
            return {"opened": "home"}

        @api.post("/api/desktop/imports/analyze", dependencies=[Depends(_control)])
        def analyze_import():
            from .desktop_import import _read
            from .field_store import Command, FieldStore, load_config
            from .field_api import status

            access.require_permission("operate")
            if home.parent != state_dir / "imports":
                raise HTTPException(409, "Open a standalone recording first.")
            try:
                _read(home, verify=True)
                start_recorder(home)
                snapshot = status(home)
                camera, = snapshot["cameras"]
                if not snapshot["online"] or camera["desired_running"]:
                    raise ValueError("The recording is not idle")
                if camera["analysis"]["frames"] and not camera["analysis"]["pending"]:
                    return {"message": "Analysis is complete."}
                FieldStore(home).control(load_config(home), Command(camera_id="cam01", action="analyze"))
            except (OSError, RuntimeError, ValueError, sqlite3.Error, KeyError, TypeError):
                raise HTTPException(409, "Check recording integrity, disk space and local worker status.") from None
            return {"message": "Analysis requested. The worker runs independently of this window."}

        @api.post("/api/desktop/recorder/start", dependencies=[Depends(_control)])
        def start():
            access.require_permission("operate")
            try:
                start_recorder(home)
            except (OSError, RuntimeError, ValueError):
                raise HTTPException(409, "Check camera configuration, disk space and the existing field owner.") from None
            return {"message": "Field recorder online. Check the streams before enabling a schedule."}

        @api.post("/api/desktop/recorder/stop", dependencies=[Depends(_control)])
        def stop():
            access.require_permission("operate")
            try:
                stop_idle_recorder(home)
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                raise HTTPException(409, "Check the recorder in its original Windows session. "
                                         "Registered services require Windows service controls.") from None
            return {"message": "The independent field recorder has stopped."}

        self.gateway = DashboardIngress(api, dist, owner_port=port, guest_port=-1, local_operations=True)
        self.gateway.owner_index = self.gateway.owner_index.replace(
            "</head>", '<meta name="al-ain-desktop" content="1">' +
            ('<meta name="al-ain-return-home" content="1">' if return_home else '') +
            ('<meta name="al-ain-import" content="1">' if imported else '') + '</head>', 1
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.gateway(scope, receive, send)
        headers = dict(scope["headers"])
        path = scope["path"]
        client = scope.get("client")
        if (not client or client[0] != "127.0.0.1" or headers.get(b"host") != self.host
                or headers.get(b"origin", self.origin) != self.origin
                or headers.get(b"sec-fetch-site", b"none") not in (b"none", b"same-origin")):
            response = PlainTextResponse("Not found", 404)
        elif path == "/api/desktop/ready" and scope["method"] == "GET":
            response = JSONResponse({"proof": self.proof, "protocol": 1}, headers={"Cache-Control": "no-store"})
        elif not secrets.compare_digest(headers.get(b"x-alain-desktop", b""), self.token):
            response = PlainTextResponse("Not found", 404)
        elif path == "/" and scope["query_string"] not in PAGES:
            response = RedirectResponse("/?workspace=field", 302)
        elif path == "/" or path.startswith(("/assets/", "/api/field/", "/api/desktop/")) or path == "/api/field":
            async def secure(message):
                if message["type"] == "http.response.start":
                    message["headers"].extend([
                        (b"referrer-policy", b"no-referrer"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"content-security-policy", b"default-src 'self'; img-src 'self' data: blob:; "
                         b"media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
                         b"frame-ancestors 'none'; object-src 'none'; base-uri 'none'"),
                    ])
                await send(message)
            return await self.gateway(scope, receive, secure)
        else:
            response = PlainTextResponse("Not found", 404)
        return await response(scope, receive, send)


class DesktopSession:
    def __init__(self, port, token):
        self.port, self._token = port, token

    def headers(self):
        return {"X-AlAin-Desktop": self._token}

    def launch(self, *options, timeout=None):
        if not BINARY.is_file():
            raise FileNotFoundError("Build the Windows operator before launching.")
        # The session credential never goes in a URL, environment or command line.
        return subprocess.run(
            [str(BINARY), "--port", str(self.port), *map(str, options)],
            input=(self._token + "\n").encode("ascii"), cwd=BINARY.parent,
            timeout=timeout, check=False,
        ).returncode


@contextmanager
def session(home, dist=BUILD / "ui", *, state_dir=None, select=None, return_home=None):
    token = secrets.token_hex(32)
    with socket.socket() as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        app = DesktopIngress(home, dist, port, token, state_dir=state_dir, select=select,
                             return_home=return_home)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False,
                                log_config=None, proxy_headers=False, ws="none",
                                timeout_graceful_shutdown=5, lifespan="on")
        server = uvicorn.Server(config)

        def serve():
            # Switching clips cancels pending HTTP ranges. On Windows the proactor
            # can lose the connection_lost callback on an aborted read, retaining
            # sockets until the shutdown timeout. Scope a selector to this one
            # HTTP-only thread and leave the recorder and global policy untouched.
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as loop:
                loop.run(server.serve(sockets=[listener]))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("Private field API failed to start")
                time.sleep(.025)
            yield DesktopSession(port, token)
        finally:
            server.should_exit = True
            thread.join(10)
            if thread.is_alive():
                raise RuntimeError("Private field API did not shut down cleanly")


def recorder_args(action, home):
    return [str(RECORDER), action, "--root", str(ROOT), "--home", str(home)]


def stop_idle_recorder(home):
    """Request a graceful exit for this campaign's user-session supervisor only."""
    from .field_api import status
    from .field_store import FieldStore
    from .hsr_schedule import armed

    snapshot = status(home, monitor=False)
    if not snapshot["online"] or not snapshot["cameras"]:
        raise HTTPException(409, "Refresh to check the recorder status.")
    # Read commands too. The displayed state may predate a request to start.
    with FieldStore(home).db() as db:
        busy = armed(db) or db.execute("SELECT 1 FROM controls WHERE until>? LIMIT 1", (time.time(),)).fetchone()
        if busy or any(c["desired_running"] or c["state"] != "stopped" or c["analysis"]["pending"]
                       for c in snapshot["cameras"]):
            raise HTTPException(409, "Disarm the schedule, stop all cameras and drain analysis first.")
    subprocess.run(recorder_args("stop", home), check=True, timeout=105, creationflags=subprocess.CREATE_NO_WINDOW,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_recorder(home):
    """Start just the supervisor and leave it independent of the foreground window."""
    from .field_api import status
    if status(home)["online"]:
        return
    child = subprocess.Popen(
        recorder_args("run", home), cwd=ROOT, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if status(home)["online"]:
            return
        if child.poll() is not None:
            raise RuntimeError("Recorder exited. Check camera configuration and the existing field owner.")
        time.sleep(.4)
    raise TimeoutError("Recorder startup is still unconfirmed. Check status before retrying.")
