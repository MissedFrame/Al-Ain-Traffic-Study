"""Exercise real MP4 admission, archive handoff and recovery without a live camera."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from traffic_api import desktop_import as imports
from traffic_api import field_recording
from traffic_api.desktop_access import AccessMiddleware, DesktopAccess
from traffic_api.field_service import FieldService
from traffic_api.field_store import load_config

API = "/api/desktop/imports"


class DesktopImportTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home, self.library = self.base / "active", self.base / "imports"
        self.home.mkdir()
        self.select = Mock()
        app = FastAPI()
        app.include_router(imports.import_router(self.home, self.library, lambda: None, self.select))
        self.client = self.enterContext(TestClient(app))

    def video(self, *, audio=False):
        if not imports.FFMPEG.is_file() or not imports.FFPROBE.is_file():
            self.skipTest("Project-local FFmpeg binaries missing")
        path = self.base / "Road survey.mp4"
        subprocess.run(
            [str(imports.FFMPEG), "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=128x96:r=24",
             *(["-f", "lavfi", "-i", "anullsrc"] if audio else []),
             "-t", "1", "-c:v", "libx264", "-threads", "1", str(path)],
            check=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        return path

    def upload(self, content, *, name="Road survey.mp4", headers=None, **query):
        return self.client.post(API, params={"name": name, **query},
                                headers={"content-type": "video/mp4", **(headers or {})}, content=content)

    def test_standalone_archive_is_disarmed_and_can_queue_unchanged_original(self):
        path = self.video()
        payload = path.read_bytes()
        sha = hashlib.sha256(payload).hexdigest()
        response = self.upload(payload, sha256=sha, line="0.1,0.25,0.9,0.65")
        self.assertEqual(response.status_code, 201, response.text)
        r = response.json()
        self.assertEqual((r["frames"], r["fps"], r["width"], r["height"]), (24, 24, 128, 96))
        self.assertEqual((r["sha256"], r["media_sha256"]), (sha, sha))
        self.assertEqual(r["bytes"], len(payload))
        self.assertFalse(r["current"])
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(self.select.call_count, 0)
        self.assertEqual(self.client.get(API).json()["entries"], [r])
        home = self.library / r["id"]
        self.assertFalse((home/"field.sqlite3").exists())
        self.assertEqual(self.client.post(f"{API}/{r['id']}/open", json={}).status_code, 200)
        self.select.assert_called_once_with(home)
        config = load_config(home)
        self.assertEqual(config.cameras[0].line, [0.1, 0.25, 0.9, 0.65])
        self.assertEqual((config.batch_size, config.requests), (1, 3))
        service = FieldService(home, config)
        service.store.initialize(config)
        service.reconcile()
        self.assertEqual(service.unavailable, set())
        self.assertFalse(service.store.wanted()["cam01"]["enabled"])
        with service.store.db() as db:
            row, = db.execute("SELECT state,sha,path,seconds FROM segments").fetchall()
        self.assertEqual((row["state"], row["sha"], row["seconds"]), ("queued", sha, 1.0))
        self.assertEqual(Path(row["path"]).read_bytes(), payload)
        self.assertEqual(path.read_bytes(), payload)

    def test_audio_preserved_with_source_and_separated_for_analysis(self):
        path = self.video(audio=True)
        data = imports.import_file(self.library, path)
        self.assertEqual(data["frames"], 24)
        self.assertNotEqual(data["sha256"], data["media_sha256"])
        home = self.library / data["id"]
        self.assertEqual((home / "source.mp4").read_bytes(), path.read_bytes())
        self.assertEqual(self.client.post(f"{API}/{data['id']}/open", json={}).status_code, 200)
        (home / "source.mp4").write_bytes(b"changed")
        self.assertEqual(self.client.post(f"{API}/{data['id']}/open", json={}).status_code, 409)

    def test_automatic_profile_is_fixed_to_verified_camera_and_line(self):
        payload = self.video().read_bytes()
        with patch.object(imports, "ready", return_value=False):
            self.assertFalse(self.client.get(API).json()["automatic_available"])
            self.assertEqual(self.upload(payload, mode="standard").status_code, 409)
        with patch.object(imports, "ready", return_value=True):
            self.assertEqual(self.upload(payload, mode="side").status_code, 422)
            self.assertEqual(self.upload(payload, mode="riders", line="0.1,0.2,0.9,0.3").status_code, 422)
            self.assertEqual(self.upload(payload, mode="arbitrary").status_code, 422)
            response = self.upload(payload, mode="aerial")
        self.assertEqual(response.status_code, 201, response.text)
        home = self.library / response.json()["id"]
        self.assertEqual(load_config(home).cameras[0].scene_profile, "overhead_consensus")
        item = imports._read(home, verify=True)
        self.assertEqual(item["analysis_mode"], "aerial")
        (home / "import.json").write_text(json.dumps(dict(item, analysis_mode="riders")))
        self.assertRaises(ValueError, imports._read, home)

    def test_fragmented_recording_checks_decoded_frames_without_header_count(self):
        source = self.video()
        destination = self.base / "fragmented.mp4"
        subprocess.run(
            [str(imports.FFMPEG), "-nostdin", "-v", "error", "-i", str(source), "-c:v", "copy",
             "-movflags", "frag_keyframe+empty_moov", str(destination)],
            check=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        item = imports.import_file(self.library, destination, mode="standard")
        self.assertEqual(item["frames"], 24)
        self.assertEqual(imports._read(self.library / item["id"], verify=True)["analysis_mode"], "standard")

    def test_review_child_uses_reserved_gpu_even_with_openvino_parent(self):
        jobs = [dict(folder="private", video="clip.mp4", mode="standard")]
        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": ""}), \
                patch.object(field_recording, "python_command", return_value=["python"]), \
                patch.object(field_recording.subprocess, "run") as launch:
            field_recording.review_batch(jobs)
            self.assertEqual(launch.call_args.kwargs["env"]["CUDA_VISIBLE_DEVICES"], "0")
            self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "")
            self.assertEqual(json.loads(launch.call_args.kwargs["input"]), jobs)

    def test_invalid_input_never_published(self):
        for bad_name in ("../input.mp4", "X:\\secret.mp4", "test.mkv", "sub/input.mp4", "NUL.mp4"):
            self.assertEqual(self.upload(b"x", name=bad_name).status_code, 422)
        for line in ("0,0,0,0", "0,0,2,1", "nan,1,1,1", "1,1,1", "0.1,0.2,0.3,0.4,0.5"):
            self.assertEqual(self.upload(b"x", line=line).status_code, 422)
        self.assertEqual(self.upload(b"x", headers={"content-type":"application/json"}).status_code, 415)
        self.assertEqual(self.upload(b"x", headers={"Content-Length":str(imports.MAX_SOURCE+1)}).status_code, 413)
        self.assertEqual(self.upload(b"x", headers={"Content-Length":"10"}).status_code, 422)
        self.assertEqual(self.upload(b"x", sha256="0"*64).status_code, 422)
        self.assertEqual(self.upload(b"garbage").status_code, 422)
        self.assertEqual(list(self.library.iterdir()), [])

    def test_reimport_creates_new_directory_and_cannot_replace(self):
        path = self.video()
        one, two = (imports.import_file(self.library, path) for _ in range(2))
        self.assertNotEqual(one["id"], two["id"])
        self.assertEqual(one["sha256"], two["sha256"])
        with patch.object(imports, "uuid4", return_value=UUID(one["id"])):
            self.assertEqual(self.upload(path.read_bytes()).status_code, 409)
        result = self.client.get(API)
        self.assertEqual(len(result.json()["entries"]), 2)
        self.assertNotIn(str(self.base), result.text)
        self.assertNotIn("rtsp://", result.text)
        self.assertEqual(self.select.call_count, 0)

    def test_altered_media_and_changed_camera_target_cannot_open(self):
        path = self.video()
        item = imports.import_file(self.library, path)
        url = f"{API}/{item['id']}/open"
        home = self.library / item["id"]
        media, = (home / "recordings/cam01").glob("*/segment-*.mp4")
        raw = media.read_bytes()
        media.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        self.assertEqual(self.client.post(url, json={}).status_code, 409)
        camera = home / "cameras.json"
        config = json.loads(camera.read_bytes())
        config["cameras"][0]["main"] = "rtsp://192.168.1.2/stream"
        camera.write_text(json.dumps(config))
        self.assertEqual(self.client.post(url, json={}).status_code, 409)
        self.assertEqual(self.client.get(API).json()["skipped"], 1)
        self.assertEqual(self.client.post(f"{API}/malformed/open", json={}).status_code, 409)
        self.assertFalse(self.select.called)

    def test_upload_validation_failure_is_cleaned_up_without_paths(self):
        with patch.object(imports, "_seal", side_effect=OSError(str(self.base))):
            response = self.upload(b"test")
        self.assertEqual(response.status_code, 409)
        self.assertNotIn(self.base.name, response.text)
        self.assertEqual(list(self.library.iterdir()), [])

    def test_standalone_permissions_allow_view_but_never_enable_capture(self):
        def api_for(index):
            identity = f"S-1-5-21-1001-1002-1003-{2000+index}"
            with patch("traffic_api.desktop_access.windows_identity", return_value=(identity, f"QA {index}")):
                registry = DesktopAccess(self.base / "state", self.home)
            app = FastAPI()
            app.include_router(registry.router())
            app.include_router(imports.import_router(self.home, self.library, lambda: None))
            app.add_middleware(AccessMiddleware, access=registry, imported=True)
            return self.enterContext(TestClient(app))

        admin = api_for(0)
        for i, role in enumerate(("operator", "viewer", "reviewer", "disabled", None), 1):
            if role:
                admin.post("/api/desktop/access/users", json={
                    "sid": f"S-1-5-21-1001-1002-1003-{2000+i}", "name": f"QA {i}", "role": role, "revision": 0,
                }).raise_for_status()
            client = api_for(i)
            self.assertEqual(client.get(API).status_code, 200 if i <= 3 else 403)
            self.assertEqual(client.post(API, json={}).status_code, 415 if role == "operator" else 403)
            for action in ("record", "record_analyze"):
                response = client.post("/api/field/control", json={"camera_id": "all", "action": action})
                self.assertEqual(response.status_code, 409 if role == "operator" else 403)
        self.assertFalse(self.library.exists())
