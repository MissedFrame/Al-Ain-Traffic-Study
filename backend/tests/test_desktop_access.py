"""Exercise Windows account policy without reading a workstation registry or starting cameras."""
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from traffic_api.desktop_access import AccessMiddleware, DesktopAccess, windows_identity
from traffic_api.field_export import Decision


OWNER = "S-1-5-21-123-456-789-1001"
MEMBER = "S-1-5-21-123-456-789-1002"
ROLE_API = "/api/desktop/access/users"
LOG_API = "/api/desktop/access/audit"


def registry(root, sid=OWNER, name="LAB\\Owner", project="test"):
    with patch("traffic_api.desktop_access.windows_identity", return_value=(sid, name)):
        return DesktopAccess(root, root / project)


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.access = registry(self.root)
        self.client = self.desk(self.access)

    def desk(self, access):
        app = FastAPI()
        app.add_middleware(AccessMiddleware, access=access)
        app.include_router(access.router())

        @app.get("/api/field")
        def status():
            return {"online": True}

        @app.post("/api/field/cam01/review")
        def review(body: Decision):
            if body.revision:
                raise HTTPException(409, "conflicting revision")
            return {"reviewer": body.reviewer}

        @app.post("/api/field/control")
        def camera():
            return {"accepted": True}

        @app.post("/api/desktop/projects")
        def create(request: Request):
            request.scope["desktop_audit_subject"] = "PILOT-07"
            return {"created": True}

        @app.get("/api/field/hsr/package")
        def package():
            return StreamingResponse(iter([b"export"]))

        @app.post("/api/field/hsr/clock-check")
        def clock_check():
            return {"accepted": True}

        return self.enterContext(TestClient(app))

    def assign(self, role, revision=0, sid=MEMBER, client=None):
        return (client or self.client).post(ROLE_API, json={
            "sid": sid, "name": "Operations", "role": role, "revision": revision,
        })

    def test_process_identity_does_not_use_user_environment(self):
        sid, _ = windows_identity()
        with patch.dict("os.environ", {"USERNAME": "untrusted", "USERDOMAIN": "untrusted"}):
            key, name = windows_identity()
        self.assertEqual(sid, key)
        self.assertNotIn("untrusted", name)

    def test_first_user_only_and_denied_unknown(self):
        self.assertEqual(self.client.get("/api/desktop/me").json()["role"], "admin")
        other = self.desk(registry(self.root, MEMBER, "LAB\\Member"))
        me = other.get("/api/desktop/me", headers={"x-user": OWNER}).json()
        self.assertEqual(me["permissions"], [])
        self.assertEqual(me["sid"], MEMBER)
        for path in ["/api/field", "/api/desktop/projects", ROLE_API, LOG_API,
                     "/api/field/cam01/studio", "/api/field/cam01/focus/456"]:
            self.assertEqual(other.get(path, headers={"x-role": "admin"}).status_code, 403)
        self.assertEqual(self.assign("admin", client=other).status_code, 403)
        self.assertEqual(self.assign("admin").status_code, 200)
        self.assertEqual(other.get(ROLE_API).status_code, 200)

    def test_live_role_changes_protect_old_and_new_routes(self):
        desk = self.desk(registry(self.root, MEMBER))
        for index, role in enumerate(["viewer", "operator", "reviewer", "lead", "disabled"]):
            self.assertEqual(self.assign(role, index).status_code, 200)
            self.assertEqual(desk.get("/api/field").status_code, 403 if role == "disabled" else 200)
            self.assertEqual(desk.post("/api/field/control", json={}).status_code,
                             200 if role in ("operator", "lead") else 403)
            for path in ["/api/desktop/recorder/start", "/api/field/hsr/schedule"]:
                self.assertEqual(desk.post(path, json={}).status_code, 404 if role in ("operator","lead") else 403)
            self.assertEqual(desk.post("/api/field/cam01/review", json={}).status_code,
                             422 if role in ("reviewer", "lead") else 403)
            self.assertEqual(desk.get("/api/field/hsr/package").status_code, 200 if role == "lead" else 403)
            self.assertEqual(desk.post("/api/field/hsr/clock-check", json={}).status_code, 200 if role == "lead" else 403)
            self.assertEqual(desk.post("/api/desktop/projects", json={}).status_code, 200 if role == "lead" else 403)
            self.assertEqual(desk.get(LOG_API).status_code, 200 if role == "lead" else 403)
            self.assertEqual(desk.get(ROLE_API).status_code, 403)
            self.assertEqual(desk.get("/api/field/cam01/unlisted").status_code, 404)

    def test_change_conflict_and_last_admin(self):
        self.assertEqual(self.assign("disabled", 1, OWNER).status_code, 409)
        self.assertEqual(self.assign("admin").status_code, 200)
        self.assertEqual(self.assign("operator").status_code, 409)
        self.assertEqual(self.assign("reviewer", 1, OWNER).status_code, 200)
        self.assertEqual(self.assign("admin", 2, OWNER).status_code, 403)
        self.assertEqual(registry(self.root).me()["role"], "reviewer")

    def test_review_override_and_export_audit(self):
        self.assign("lead")
        other = self.desk(registry(self.root, MEMBER, "LAB\\Member", "north"))
        body = dict(reviewer="SPOOFED", revision=0, session_id="private123", shift_id="secret123",
                    label="HV", track_id=15)
        path = "/api/field/cam01/review"
        self.assertEqual(other.post(path, json=body).json()["reviewer"], "LAB Member")
        self.assertEqual(other.post(path, json=dict(body, revision=1)).status_code, 409)
        self.assertEqual(other.get("/api/field/hsr/package?media=true").content, b"export")
        self.assertEqual(other.post("/api/field/hsr/clock-check", json={
            "camera_id": "cam02", "reference": "PRIVATE",
        }).status_code, 200)
        other.post("/api/desktop/projects", json={"camera": "rtsp://PRIVATE"})
        history = self.client.get(LOG_API)
        self.assertEqual(history.headers["cache-control"], "no-store")
        self.assertNotRegex(history.text, "SPOOFED|private123|secret123|PRIVATE|rtsp://")
        events = history.json()["items"]
        self.assertEqual([e["subject"] for e in events if e["action"] == "survey.clock_check"], ["cam02", "cam02"])
        reviewed = [e for e in events if e["action"] == "review.save"]
        self.assertEqual([(e["outcome"],e["status"]) for e in reviewed],
                         [("failed",409), ("started",None), ("success",200), ("started",None)])
        self.assertEqual(reviewed[0]["subject"], "cam01 · track 15 · HV")
        self.assertEqual(reviewed[0]["project"], "north")
        self.assertEqual(reviewed[0]["sid"], MEMBER)
        self.assertEqual(reviewed[0]["operation"], reviewed[1]["operation"])
        self.assertTrue(any(e["action"] == "export.survey" and e["outcome"] == "success" for e in events))

    def test_locked_registry_cannot_rebootstrap_or_bypass(self):
        with self.access._db(write=True) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM events")
        self.access.path.rename(self.root / "preserved.sqlite3")
        self.assertEqual(self.client.post("/api/field/control", json={}).status_code, 503)
        with self.assertRaises(OSError):
            registry(self.root, MEMBER)

    def test_redacted_project_and_role_traces(self):
        self.assign("operator")
        self.client.post("/api/desktop/projects", json={"input": "never persisted"})
        page = self.client.get(LOG_API).json()["items"]
        self.assertNotIn("never persisted", json.dumps(page))
        self.assertEqual(page[0]["subject"], "PILOT-07")
        role_events = [e for e in page if e["action"] in ("access.update", "access.role")]
        self.assertEqual(len(role_events), 3)
        self.assertEqual(len({e["operation"] for e in role_events}), 1)

    def test_non_web_controls_and_pagination(self):
        other = registry(self.root, MEMBER)
        with self.assertRaises(PermissionError):
            with other.action("operate", "recorder.start"):
                self.fail("unassigned member entered start")
        self.assign("operator")
        with self.assertRaises(ValueError):
            with other.action("operate", "recorder.stop"):
                raise ValueError("private credentials")
        for _ in range(24):
            with other.action("operate", "recorder.start"):
                pass
        recent = self.client.get(LOG_API).json()
        earlier = self.client.get(LOG_API, params={"before": recent["next"]}).json()
        self.assertEqual(len(recent["items"]), 50)
        self.assertTrue(all(e["id"] < recent["next"] for e in earlier["items"]))
        items = recent["items"] + earlier["items"]
        self.assertTrue(any(e["outcome"] == "failed" for e in items))
        self.assertTrue(any(e["outcome"] == "denied" for e in items))
        self.assertNotIn("private credentials", json.dumps(items))

    def test_reject_invalid_roles_and_large_decisions(self):
        self.assertEqual(self.assign("supervisor").status_code, 422)
        self.assertEqual(self.assign("admin", sid="Owner").status_code, 422)
        self.assertEqual(self.client.post("/api/field/cam01/review", json={"text": "x"*9000}).status_code, 422)
        self.assertEqual(self.client.post("/api/field/control", content=b"{}").status_code, 415)
