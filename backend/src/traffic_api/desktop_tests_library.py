"""Private Review Studio access to completed, isolated simulation copies."""
from copy import copy
from functools import lru_cache
from pathlib import Path
import re
import sqlite3
from uuid import UUID

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from dataset_tools.paths import _absolute_path_without_reparse
from .desktop_access import AccessMiddleware
from .desktop_review import review_router
from .tmc_api import tmc_router
from .field_api import field_router
from .field_media_archive import _regular
from .field_profile import MAX_CAMERAS
from .field_store import load_config


class TestRecording(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str
    name: str = Field(max_length=128)
    saved: str = Field(max_length=50)
    order: int
    cameras: int = Field(ge=1, le=MAX_CAMERAS)
    shifts: int
    segments: int
    frames: int
    tracks: int
    crossings: int
    unknown: int
    unknown_crossings: int
    bytes: int
    fps: float | None
    legacy: bool
    hsr: bool


def read_run(folder: Path):
    if str(UUID(folder.name)) != folder.name:
        raise ValueError("Invalid run ID")
    _absolute_path_without_reparse(folder)
    for item in ("field.sqlite3", "cameras.json", "run.json"):
        size = _regular(folder / item).st_size
        if not size or (item == "run.json" and size > 4096):
            raise ValueError("Incomplete simulation copy")
    run = TestRecording.model_validate_json((folder / "run.json").read_bytes())
    if run.id != folder.name:
        raise ValueError("Simulation ID mismatch")
    return run


def catalog(root: Path):
    entries = []
    skipped = 0
    if root.is_dir():
        try:
            folders = list(_absolute_path_without_reparse(root).iterdir())
        except (OSError, ValueError):
            return {"entries": entries, "skipped": 1}
        for folder in folders:
            if folder.name.startswith("."):
                continue
            try:
                entries.append(read_run(folder))
            except (ValueError, OSError):
                skipped += 1
    entries.sort(key=lambda item: item.saved, reverse=True)
    entries.sort(key=lambda item: item.order)
    return {"entries": entries, "skipped": skipped}


_PREFIX = "/api/desktop/test-runs/"
_PATH = re.compile(r"([a-f0-9-]{36})(/field(?:/.*)?)")
_READ = re.compile(r"/field(?:/hsr/package|/cam[0-9]{2}/(?:shifts|package|review/frame|studio(?:/[a-f0-9-]{36}/[0-9]+(?:/frame|/overlay)?)?))?")
_SAVE = re.compile(r"/field/cam[0-9]{2}/review")
_TMC_READ = re.compile(r"/field/cam[0-9]{2}/tmc/(?:source|jobs/[0-9a-f]{64}(?:/events|/ledger|/export)?)")
_TMC_WRITE = re.compile(r"/field/cam[0-9]{2}/tmc/(?:suggest|jobs(?:/[0-9a-f]{64}/(?:decisions|manual|validate|freeze|reopen|retry))?)")


class TestRunRoutes:
    """Bind each request to its own archive. No recorder or survey control is exposed."""

    def __init__(self, app, *, root, access, control):
        self.app, self.root, self.access, self.control = app, root, access, control
        self.handler = lru_cache(maxsize=4)(self._build)

    def _build(self, home):
        api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        # Reuse Windows identity and audit storage, with the run ID as the audit project.
        access = copy(self.access)
        access.project = home.name
        api.add_middleware(AccessMiddleware, access=access)

        @api.get("/api/field")
        def cameras():
            config = load_config(home)
            return dict(cameras=[dict(camera_id=c.camera_id, name=c.name, scene=c.scene_profile)
                                 for c in config.cameras])

        api.include_router(review_router(home))
        api.include_router(tmc_router(home, access))
        api.include_router(field_router(home, lambda: None, self.control))
        return api

    def _resolve(self, key):
        home = self.root / key
        read_run(home)
        config = load_config(home)
        if config.archive or any(url and not url.startswith("rtsp://127.0.0.1:")
                                 for c in config.cameras for url in (c.main, c.sub)):
            raise ValueError("Local simulation required")
        return self.handler(home)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(_PREFIX):
            return await self.app(scope, receive, send)
        match = _PATH.fullmatch(scope["path"][len(_PREFIX):])
        if match and ((scope["method"] == "GET" and (_READ.fullmatch(match[2]) or _TMC_READ.fullmatch(match[2])))
                      or (scope["method"] == "POST" and (_SAVE.fullmatch(match[2]) or _TMC_WRITE.fullmatch(match[2])))):
            try:
                handler = await run_in_threadpool(self._resolve, match[1])
            except (ValueError, OSError, sqlite3.Error):
                pass
            else:
                path = "/api" + match[2]
                return await handler({**scope, "path": path, "raw_path": path.encode("ascii")}, receive, send)
        return await JSONResponse({"detail": "Test recording unavailable."}, status_code=404,
                                  headers={"Cache-Control": "no-store"})(scope, receive, send)
