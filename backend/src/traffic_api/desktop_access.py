"""Workstation authorization for a Windows user session, independent of camera databases."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from dataset_tools.paths import _absolute_path_without_reparse
from study_classification.itc import REVIEW_CLASSES

PERMISSIONS = {
    "admin": ("view", "operate", "review", "export", "setup", "audit", "manage"),
    "lead": ("view", "operate", "review", "export", "setup", "audit"),
    "operator": ("view", "operate"),
    "reviewer": ("view", "review"),
    "viewer": ("view",),
    "disabled": (),
    "unassigned": (),
}
SID = r"^S-1-[0-9]{1,15}(?:-[0-9]{1,10}){1,15}$"
STORAGE_ERRORS = (OSError, sqlite3.Error)
UNAVAILABLE = "Account or audit storage unavailable. Check the workstation data folder."


def windows_identity() -> tuple[str, str]:
    """Bind to the launcher process token. Names and environment variables never grant rights."""
    if os.name != "nt":
        # Keep local development and isolated backend tests usable on POSIX.
        import pwd
        uid = os.getuid()
        return f"S-1-22-1-{uid}", pwd.getpwuid(uid).pw_name

    from ctypes import wintypes as win
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = win.HANDLE
    kernel.LocalFree.argtypes = [win.HLOCAL]
    kernel.LocalFree.restype = win.HLOCAL
    kernel.CloseHandle.argtypes = [win.HANDLE]
    advapi.OpenProcessToken.argtypes = [win.HANDLE, win.DWORD, ctypes.POINTER(win.HANDLE)]
    advapi.GetTokenInformation.argtypes = [
        win.HANDLE, ctypes.c_int, win.LPVOID, win.DWORD, ctypes.POINTER(win.DWORD)
    ]
    advapi.ConvertSidToStringSidW.argtypes = [win.LPVOID, ctypes.POINTER(win.LPWSTR)]
    advapi.LookupAccountSidW.argtypes = [
        win.LPCWSTR, win.LPVOID, win.LPWSTR, ctypes.POINTER(win.DWORD),
        win.LPWSTR, ctypes.POINTER(win.DWORD), ctypes.POINTER(win.DWORD),
    ]
    token = win.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = win.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))  # TokenUser
        data = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, data, needed, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.c_void_p.from_buffer(data)  # First field in TOKEN_USER
        value = win.LPWSTR()
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(value)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            key = value.value
        finally:
            kernel.LocalFree(ctypes.cast(value, ctypes.c_void_p))
        name, domain = ctypes.create_unicode_buffer(512), ctypes.create_unicode_buffer(512)
        n, d, kind = win.DWORD(len(name)), win.DWORD(len(domain)), win.DWORD()
        if advapi.LookupAccountSidW(None, sid, name, ctypes.byref(n), domain, ctypes.byref(d), ctypes.byref(kind)):
            return key, (domain.value + "\\" + name.value).lstrip("\\")
        return key, key  # Offline directory lookup failed. The token still identifies the user.
    finally:
        kernel.CloseHandle(token)


class Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sid: str = Field(pattern=SID, max_length=184)
    name: str = Field(min_length=1, max_length=128)
    role: Literal["admin", "lead", "operator", "reviewer", "viewer", "disabled"]
    revision: int = Field(ge=0, le=2**31-1)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        if not value.strip() or not value.isprintable() or "://" in value or "@" in value:
            raise ValueError("Use a short display name")
        return value.strip()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class DesktopAccess:
    def __init__(self, state_dir: Path, home: Path):
        self.sid, self.name = windows_identity()
        if not re.fullmatch(SID, self.sid):
            raise PermissionError("Cannot identify the current Windows account")
        self.reviewer = re.sub(r"[@\r\n\t/\\:]+", " ", self.name).strip()[:60] or self.sid[:60]
        self.project = home.name if re.fullmatch("[a-zA-Z0-9_-]{1,80}", home.name) else "field"
        state_dir.mkdir(parents=True, exist_ok=True)
        folder = _absolute_path_without_reparse(state_dir) / "access"
        self.path = folder / "accounts.sqlite3"
        try:
            folder.mkdir()
        except FileExistsError:
            # The absence of a database in an existing directory is a recovery issue.
            # Never promote a new administrator on an empty or damaged registry.
            _absolute_path_without_reparse(folder)
        else:
            with self._db(create=True) as db:
                db.execute("""CREATE TABLE users(
                    sid TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, revision INTEGER NOT NULL,
                    updated TEXT NOT NULL)""")
                db.execute("""CREATE TABLE events(
                    id INTEGER PRIMARY KEY, utc TEXT NOT NULL, sid TEXT NOT NULL, name TEXT NOT NULL,
                    role TEXT NOT NULL, project TEXT NOT NULL, action TEXT NOT NULL, subject TEXT NOT NULL,
                    outcome TEXT NOT NULL, status INTEGER, operation TEXT NOT NULL)""")
                for event in ("DELETE", "UPDATE"):
                    db.execute(f"""CREATE TRIGGER immutable_{event} BEFORE {event} ON events BEGIN
                        SELECT RAISE(ABORT,'Audit events are immutable'); END""")
                db.execute("INSERT INTO users VALUES(?,?,'admin',1,?)", (self.sid, self.name, _now()))
                self._event(db, "admin", "access.bootstrap", "allowed", subject=self.sid)
        with self._db(write=True) as db:
            if not db.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
                raise PermissionError("Restore the workstation account registry")
            role = self._role(db)
            self._event(db, role, "session.open", "allowed" if self.allowed(role, "view") else "denied")

    @contextmanager
    def _db(self, *, create=False, write=False):
        file = self.path
        if file.resolve() != file or (not create and (not file.is_file() or file.stat().st_nlink != 1)):
            raise OSError(UNAVAILABLE)
        conn = sqlite3.connect(file.as_uri() + ("?mode=rwc" if create else "?mode=rw"), uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                if create or write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    def _role(self, db):
        row = db.execute("SELECT role FROM users WHERE sid=?", (self.sid,)).fetchone()
        return row[0] if row and row[0] in PERMISSIONS else "unassigned"

    @staticmethod
    def allowed(role, permission):
        if permission == "tmc_draft":
            return bool({"operate", "setup", "review"}.intersection(PERMISSIONS.get(role, ())))
        return permission == "identity" or permission in PERMISSIONS.get(role, ())

    def me(self):
        with self._db() as db:
            role = self._role(db)
        return dict(sid=self.sid, name=self.name, reviewer=self.reviewer, role=role, permissions=PERMISSIONS[role])

    def require_permission(self, permission):
        with self._db() as db:
            if not self.allowed(self._role(db), permission):
                raise PermissionError("This account does not have permission for this action")

    def _event(self, db, role, action, outcome, *, subject="", status=None, operation=None):
        db.execute("INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?,?)",
                   (_now(), self.sid, self.name, role, self.project, action, subject, outcome, status,
                    operation or uuid4().hex))

    def begin(self, permission, action, subject=""):
        # Capture the role and record intent before exposing a write or download.
        with self._db(write=bool(action)) as db:
            role = self._role(db)
            if not self.allowed(role, permission):
                self._event(db, role, action or permission, "denied", subject=subject, status=403)
                return None
            op = uuid4().hex if action else ""
            if action:
                self._event(db, role, action, "started", subject=subject, operation=op)
            return (role, action, subject, op)

    def end(self, entry, status):
        role, action, subject, op = entry
        outcome = "success" if 200 <= status < 300 else "denied" if status == 403 else "failed"
        with self._db(write=True) as db:
            self._event(db, role, action, outcome, subject=subject, status=status, operation=op)

    @contextmanager
    def action(self, permission, action):
        entry = self.begin(permission, action)
        if entry is None:
            raise PermissionError("This account cannot manage the field recorder")
        try:
            yield
        except BaseException:
            self.end(entry, 500)
            raise
        else:
            self.end(entry, 200)

    def assign(self, item, operation=None):
        with self._db(write=True) as db:
            if self._role(db) != "admin":
                raise HTTPException(403, "Administrator access required")
            old = db.execute("SELECT * FROM users WHERE sid=?", (item.sid,)).fetchone()
            if item.revision != (old["revision"] if old else 0):
                raise HTTPException(409, "This account changed. Refresh before trying again.")
            if old and old["role"] == "admin" and item.role != "admin":
                if db.execute("SELECT count(*) FROM users WHERE role='admin'").fetchone()[0] < 2:
                    raise HTTPException(409, "Assign another administrator first.")
            db.execute("INSERT OR REPLACE INTO users VALUES(?,?,?,?,?)",
                       (item.sid, item.name, item.role, item.revision+1, _now()))
            previous = old["role"] if old else "unassigned"
            self._event(db, "admin", "access.role", "success", subject=f"{item.sid} · {previous} → {item.role}",
                        operation=operation)
            return {"revision": item.revision + 1}

    def router(self):
        router = APIRouter(prefix="/api/desktop")

        @router.get("/me")
        def current():
            return self.me()

        @router.get("/access/users")
        def users():
            with self._db() as db:
                return {"items": [dict(row) for row in db.execute("SELECT * FROM users ORDER BY name, sid")]}

        @router.post("/access/users")
        def grant(item: Assignment, request: Request):
            return self.assign(item, request.scope.get("desktop_operation"))

        @router.get("/access/audit")
        def events(before: int | None = Query(default=None, gt=0, lt=2**63-1)):
            with self._db() as db:
                page = db.execute("SELECT * FROM events WHERE id<? ORDER BY id DESC LIMIT 51",
                                  (before or 2**63-1,)).fetchall()
                return {"items": [dict(row) for row in page[:50]], "next": page[49]["id"] if len(page) > 50 else None}

        return router


# New endpoints must opt in explicitly. Never use a user-provided path as the event name.
_RULES = [
    ("GET", r"/desktop/me", "identity", ""),
    ("GET", r"/desktop/access/users", "manage", ""),
    ("POST", r"/desktop/access/users", "manage", "access.update"),
    ("GET", r"/desktop/access/audit", "audit", ""),
    ("GET", r"/desktop/projects", "view", ""),
    ("POST", r"/desktop/workspace/home", "view", "workspace.home"),
    ("GET", r"/desktop/test-runs", "view", ""),
    ("GET", r"/desktop/imports", "view", ""),
    ("POST", r"/desktop/imports", "operate", "import.create"),
    ("POST", r"/desktop/imports/([a-f0-9-]{36})/open", "view", "import.open"),
    ("POST", r"/desktop/imports/analyze", "operate", "import.analyze"),
    ("GET", r"/desktop/projects/template", "setup", ""),
    ("POST", r"/desktop/projects", "setup", "project.create"),
    ("POST", r"/desktop/projects/validate", "setup", "project.validate"),
    ("POST", r"/desktop/projects/([A-Za-z0-9_-]{1,80})/open", "view", "project.open"),
    ("POST", r"/desktop/recorder/start", "operate", "recorder.start"),
    ("POST", r"/desktop/recorder/stop", "operate", "recorder.stop"),
    ("GET", r"/field(?:/hsr)?", "view", ""),
    ("GET", r"/field/(cam\d\d)/(?:preview|focus/\d+|shifts|review(?:/frame)?)", "view", ""),
    ("GET", r"/field/(cam\d\d)/studio", "view", ""),
    ("GET", r"/field/(cam\d\d)/tmc/(?:source|jobs/[a-f0-9]{64}(?:/events)?)", "view", ""),
    ("GET", r"/field/(cam\d\d)/tmc/jobs/[a-f0-9]{64}/(?:export|ledger)", "export", "export.tmc"),
    ("POST", r"/field/(cam\d\d)/tmc/suggest", "tmc_draft", "tmc.suggest"),
    ("POST", r"/field/(cam\d\d)/tmc/jobs", "tmc_draft", "tmc.recount"),
    ("POST", r"/field/(cam\d\d)/tmc/jobs/[a-f0-9]{64}/decisions", "tmc_draft", "tmc.review"),
    ("POST", r"/field/(cam\d\d)/tmc/jobs/[a-f0-9]{64}/manual", "tmc_draft", "tmc.manual"),
    ("POST", r"/field/(cam\d\d)/tmc/jobs/[a-f0-9]{64}/reopen", "tmc_draft", "tmc.reopen"),
    ("POST", r"/field/(cam\d\d)/tmc/jobs/[a-f0-9]{64}/retry", "tmc_draft", "tmc.retry"),
    ("POST", r"/field/(cam\d\d)/tmc/jobs/[a-f0-9]{64}/validate", "review", "tmc.validate"),
    ("POST", r"/field/(cam\d\d)/tmc/jobs/[a-f0-9]{64}/freeze", "setup", "tmc.freeze"),
    ("GET", r"/field/(cam\d\d)/studio/[a-f0-9-]+/\d+(?:/frame|/overlay)?", "view", ""),
    ("GET", r"/field/(cam\d\d)/export", "export", "export.counts"),
    ("GET", r"/field/(cam\d\d)/package", "export", "export.shift"),
    ("POST", r"/field/(cam\d\d)/review", "review", "review.save"),
    ("POST", r"/field/control", "operate", "camera.control"),
    ("POST", r"/field/hsr/schedule", "operate", "survey.schedule"),
    ("POST", r"/field/hsr/tubes", "setup", "survey.tubes"),
    ("GET", r"/field/hsr/evidence", "setup", ""),
    ("POST", r"/field/hsr/evidence", "setup", "survey.evidence"),
    ("POST", r"/field/hsr/clock-check", "setup", "survey.clock_check"),
    ("GET", r"/field/hsr/package", "export", "export.survey"),
    ("GET", r"/field/hsr/tmc(?:/check)?", "view", ""),
    ("GET", r"/field/hsr/tmc/package", "export", "export.tmc_campaign"),
]
_RULES = [(method, re.compile("/api" + path), permission, action)
          for method, path, permission, action in _RULES]


def _route(scope):
    for method, pattern, permission, action in _RULES:
        if scope["method"] == method and (match := pattern.fullmatch(scope["path"])):
            return permission, action, match[1] if match.groups() else ""
    return None


async def _small_body(receive, limit=8192):
    payload = bytearray()
    while True:
        part = await receive()
        if part["type"] != "http.request":
            raise ValueError("Disconnected request")
        payload.extend(part.get("body", b""))
        if len(payload) > limit:
            raise ValueError("Too large")
        if not part.get("more_body"):
            break
    message = json.loads(payload)
    if not isinstance(message, dict):
        raise ValueError("Invalid request")
    return message


def _describe(action, subject, data):
    camera, command = data.get("camera_id"), data.get("action")
    if action == "camera.control" and isinstance(camera, str) and re.fullmatch("cam[0-9]{2}|all", camera):
        if command in ("record", "record_analyze", "stop", "analyze", "pause"):
            return camera + " · " + command
    if action == "survey.schedule" and isinstance(data.get("enabled"), bool):
        return "arm" if data["enabled"] else "disarm"
    if action == "survey.clock_check" and isinstance(camera, str) and re.fullmatch("cam[0-9]{2}", camera):
        return camera
    if action == "review.save":
        track, label = data.get("track_id"), data.get("label")
        if type(track) is int and 0 < track < 2**63 and label in REVIEW_CLASSES:
            result = f"{subject} · track {track} · {label}"
            # Record canonical evidence IDs only, never free-form analyst input.
            for identifier in ("shift_id", "session_id"):
                value = data.get(identifier)
                if isinstance(value, str) and re.fullmatch("[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", value):
                    result += f" · {identifier[:-3]} {value}"
            return result
    return subject


class AccessMiddleware:
    def __init__(self, app, access, imported=False):
        self.imported = imported
        self.app, self.access = app, access

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def error(code, detail):
            return await JSONResponse({"detail": detail}, status_code=code,
                                      headers={"Cache-Control": "no-store"})(scope, receive, send)

        rule = _route(scope)
        if not rule:
            return await error(404, "Unknown desktop action.")
        permission, action, subject = rule
        # Limit the few requests that need server-side attribution or action summaries.
        # Never read survey uploads, project configuration or media into the audit log.
        body = None
        invalid = None
        if action.startswith("tmc.") or action in (
            "review.save", "camera.control", "survey.schedule", "survey.clock_check", "access.update"
        ):
            media = dict(scope["headers"]).get(b"content-type", b"").split(b";", 1)[0].strip().lower()
            if media != b"application/json":
                invalid = 415
            else:
                try:
                    # A full 100,000-journey observer reference exceeds 4 MiB.
                    # Keep the larger transport budget specific to TMC validation.
                    limit = {"tmc.recount": 4 * 1024**2, "tmc.validate": 32 * 1024**2}.get(action, 8192)
                    data = await _small_body(receive, limit)
                    subject = _describe(action, subject, data)
                    if self.imported and action == "camera.control" and data.get("action") not in ("stop", "pause", "analyze"):
                        invalid = 409
                    if action == "review.save":
                        data["reviewer"] = self.access.reviewer
                    if action.startswith("tmc."):
                        data.pop("reviewer", None)
                    if action == "access.update":
                        Assignment.model_validate(data)
                    body = json.dumps(data, allow_nan=False).encode()
                except (ValueError, RecursionError):
                    invalid = 422
        try:
            entry = await run_in_threadpool(self.access.begin, permission, action, subject)
        except STORAGE_ERRORS:
            return await error(503, UNAVAILABLE)
        if entry is None:
            return await error(403, "Your Windows account does not have permission for this action.")

        status = 500
        sent = False
        scope["desktop_operation"] = entry[3]

        async def secured_send(message):
            nonlocal status, sent
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [(k, v) for k, v in message["headers"] if k.lower() != b"cache-control"]
                message["headers"].append((b"cache-control", b"no-store"))
            await send(message)
            if message["type"] == "http.response.pathsend" or (
                message["type"] == "http.response.body" and not message.get("more_body")
            ):
                sent = True

        async def forwarded():
            nonlocal body
            if body is not None:
                content, body = body, None
                return {"type": "http.request", "body": content, "more_body": False}
            return await receive()

        try:
            if invalid:
                status, sent = invalid, True
                return await error(invalid, "Check the request format and values.")
            if body is not None:
                headers = [(k, v) for k, v in scope["headers"] if k.lower() != b"content-length"]
                scope = {**scope, "headers": headers + [(b"content-length", str(len(body)).encode())]}
            await self.app(scope, forwarded, secured_send)
        finally:
            if action:
                # Routers supply a validated ID or export mode after parsing.
                # No private configuration, video paths or request bodies are logged.
                if action in ("project.create", "project.validate", "import.create", "export.survey"):
                    project = scope.get("desktop_audit_subject")
                    if isinstance(project, str) and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", project):
                        entry = (entry[0], entry[1], project, entry[3])
                await run_in_threadpool(self.access.end, entry, status if sent else 499)
