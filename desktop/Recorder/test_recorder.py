"""Local service integration tests. All owners and catalogues belong to this test."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess as sp
from tempfile import TemporaryDirectory
import time
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
HOST = ROOT / "output/desktop/Recorder/AlAin.Recorder.exe"
PYTHON = ROOT / ".toolchain/python/cpython-3.12-windows-x86_64-none/python.exe"


def wait_for(condition, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(.2)
    raise AssertionError(f"Expected state did not arrive in {seconds}s")


@unittest.skipUnless(os.name == "nt", "Windows recorder")
class RecorderHost(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(dir=ROOT / "output", prefix="Recorder Test ")
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.config = self.home / "cameras.json"
        # Standby tests never request capture. The active test uses a second
        # isolated, loopback-only MediaMTX listener with an FFmpeg test card.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.config.write_text(json.dumps(dict(
            cameras=[dict(camera_id="cam01", name="Unarmed test", main="rtsp://127.0.0.1:1234/cam")],
            relay_port=self.port, segment_seconds=3, reserve_gib=1, shift_hours=.25,
        )))
        self.flags = ["--root", str(ROOT), "--home", str(self.home)]

    def command(self, action):
        return sp.run([HOST, action, *self.flags], capture_output=True, text=True, timeout=110,
                      creationflags=sp.CREATE_NO_WINDOW)

    def launch(self, legacy=False):
        args = [HOST, "run", *self.flags]
        if legacy:
            args = [PYTHON, "-I", "-S", ROOT/"scripts/run-python.py", "--venv", ROOT/"backend/.venv",
                    "--", ROOT/"scripts/field-cameras.py"]
        proc = sp.Popen(args, cwd=ROOT, stdout=sp.DEVNULL, stderr=sp.DEVNULL, stdin=sp.DEVNULL,
                        env=dict(os.environ, ALAIN_FIELD_HOME=str(self.home)), creationflags=sp.CREATE_NO_WINDOW)

        def cleanup():
            if proc.poll() is None:
                # Last resort confined to this disposable field home, even on test failure.
                (self.home / "field.stop").touch()
                proc.wait(100)

        self.addCleanup(cleanup)

        def check():
            if proc.poll() is not None:
                self.fail(f"Owner exited during startup with {proc.returncode}")
            return self.heartbeat() and (legacy or self.command("status").returncode == 0)

        wait_for(check)
        return proc

    def heartbeat(self):
        dbfile = self.home / "field.sqlite3"
        if not dbfile.exists():
            return None
        try:
            with closing(sqlite3.connect(dbfile.as_uri() + "?mode=ro", uri=True)) as db:
                return db.execute("SELECT updated FROM service").fetchone()[0]
        except (TypeError, sqlite3.Error):
            return None

    def assert_offline(self, recorded=False):
        wait_for(lambda: self.heartbeat() == 0 and not (self.home / "relay.generated.yml").exists())
        self.assertEqual(self.command("status").returncode, 1)
        with closing(sqlite3.connect((self.home / "field.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT until, enabled FROM controls").fetchone(), (0, 0))
            self.assertEqual(bool(db.execute("SELECT COUNT(*) FROM segments").fetchone()[0]), recorded)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_standby_ownership_and_stop(self):
        self.assertEqual(self.command("check").returncode, 0)
        self.assertFalse((self.home / "field.sqlite3").exists())
        self.assertEqual(self.command("status").returncode, 1)
        proc = self.launch()
        self.assertEqual(self.command("run").returncode, 1)
        self.assertIsNone(proc.poll())
        self.assertEqual(self.command("stop").returncode, 0)
        self.assertEqual(proc.wait(10), 0)
        self.assert_offline()

    def test_supervisor_loss_and_restart(self):
        proc = self.launch()
        proc.kill()  # Only this test's idle user-mode supervisor.
        proc.wait(10)
        self.assert_offline()
        proc = self.launch()
        (self.home / "field.stop").touch()
        self.assertEqual(proc.wait(20), 0)
        self.assert_offline()

    def test_loss_during_loopback_capture(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            source_port = sock.getsockname()[1]
        self.assertNotEqual(source_port, self.port)
        source = f"rtsp://127.0.0.1:{source_port}/test"
        cfg = json.loads(self.config.read_bytes())
        cfg["cameras"][0]["main"] = source
        self.config.write_text(json.dumps(cfg))
        (self.home / "source.yml").write_text(json.dumps(dict(
            rtspAddress=f"127.0.0.1:{source_port}", rtspTransports=["tcp"],
            rtmp=False, hls=False, webrtc=False, moq=False, srt=False, api=False,
            authInternalUsers=[dict(user="any", ips=["127.0.0.1/32"],
                                     permissions=[dict(action="publish"), dict(action="read")])],
            paths={"test": dict(source="publisher")},
        )))

        def start_fixture(*args):
            child = sp.Popen(args, cwd=self.home, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                             env={k: v for k, v in os.environ.items() if not k.upper().startswith("MTX_")},
                             creationflags=sp.CREATE_NO_WINDOW)

            def finish():
                if child.poll() is None:
                    child.terminate()
                child.wait(10)

            self.addCleanup(finish)
            time.sleep(1)
            self.assertIsNone(child.poll())

        start_fixture(ROOT/".toolchain/mediamtx/mediamtx.exe", "source.yml")
        start_fixture(ROOT/".toolchain/ffmpeg/bin/ffmpeg.exe", "-nostdin", "-re", "-f", "lavfi", "-i",
                      "testsrc2=size=320x180:rate=10", "-an", "-c:v", "libx264", "-threads", "1",
                      "-g", "10", "-bf", "0", "-preset", "ultrafast", "-tune", "zerolatency",
                      "-f", "rtsp", "-rtsp_transport", "tcp", source)
        proc = self.launch()
        sp.run([PYTHON, "-I", "-S", ROOT/"scripts/run-python.py", "--venv", ROOT/"backend/.venv", "--", "-c",
                "from pathlib import Path; import sys; home=Path(sys.argv[1]); "
                "from backend.src.traffic_api.field_store import Command,FieldStore,load_config; "
                "FieldStore(home).control(load_config(home), Command(camera_id='cam01',action='record'))",
                self.home], cwd=ROOT, check=True, timeout=12, creationflags=sp.CREATE_NO_WINDOW)

        def sealed():
            with closing(sqlite3.connect((self.home / "field.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                return db.execute("SELECT path,sha FROM segments ORDER BY id").fetchall()

        wait_for(sealed, seconds=45)
        proc.kill()
        proc.wait(10)
        self.assert_offline(recorded=True)
        self.assertFalse(list(self.home.rglob("*.mp4.part")))
        clips = sealed()
        for path, digest in clips:
            self.assertTrue(Path(path).is_relative_to(self.home))
            self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(), digest)
        # Starting another manager preserves evidence and never resumes capture.
        proc = self.launch()
        self.assertEqual(self.command("stop").returncode, 0)
        self.assertEqual(proc.wait(10), 0)
        self.assert_offline(recorded=True)
        self.assertEqual(clips, sealed())

    def test_legacy_owner_cannot_be_stopped_or_replaced(self):
        proc = self.launch(legacy=True)
        self.assertEqual(self.command("run").returncode, 1)
        self.assertEqual(self.command("stop").returncode, 1)
        self.assertFalse((self.home / "field.stop").exists())
        self.assertIsNone(proc.poll())
        (self.home / "field.stop").touch()
        self.assertEqual(proc.wait(20), 0)
        self.assert_offline()

    def test_inactive_marker_and_malformed_config(self):
        (self.home / f"desktop-ready-{uuid4().hex}.run").touch()
        self.assertEqual(self.command("status").returncode, 1)
        self.assertEqual(self.command("stop").returncode, 1)
        self.config.write_text('{"private":"example-secret"}')
        for action in ("run", "check"):
            result = self.command(action)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("example-secret", result.stdout + result.stderr)
        self.assertFalse((self.home / "field.sqlite3").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
