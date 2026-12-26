"""Local CLI checks using only disposable media and a stub engine."""

from hashlib import sha256
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class TestTmcFieldEvidence(unittest.TestCase):
    def setUp(self):
        self.prepare = runpy.run_path(str(ROOT / "scripts/tmc-field-evidence.py"))["prepare"]
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.run_dir = root / "retained"
        self.run_dir.mkdir()
        self.output = root / "fresh"
        self.video = self.run_dir / "retained-input.mp4"
        self.video.write_bytes(b"test")
        digest = sha256(b"test").hexdigest()
        self.status = dict(
            run_id="retained",
            state="completed",
            drain_state="drained",
            accepted_frames=2,
            processed_frames=2,
            rejected_frames=0,
            journal_pending=0,
            input_sha256=digest,
            worker_trace_sha256="a" * 64,
            retention=dict(bytes=4, sha256=digest, duration_seconds=1.0),
        )
        (self.run_dir / "status.json").write_text(json.dumps(self.status))
        self.loader = self.enterContext(patch("vision.field_worker.load_engine"))

    def test_complete_hashes_and_no_overwrite(self):
        engine = self.loader.return_value
        engine.process.return_value = dict(frames=2, uvh_samples=1, session_id="s", frame_geometry={})
        manifest = self.prepare(self.run_dir, self.output)
        self.assertEqual(
            manifest["result_sha256"], sha256((self.output / "000.json").read_bytes()).hexdigest()
        )
        self.assertEqual([manifest], json.loads((self.output / "complete.json").read_bytes()))
        self.assertEqual(engine.process.call_args.args[0]["scene_profile"], "dense_precision")
        engine.close.assert_called_once()
        with self.assertRaises(ValueError):
            self.prepare(self.run_dir, self.output)
        with self.assertRaises(ValueError):
            self.prepare(self.run_dir, self.run_dir / "analysis")
        self.loader.assert_called_once()

    def test_media_mutation_prevents_inference(self):
        self.video.write_bytes(b"EDIT")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.prepare(self.run_dir, self.output)
        self.loader.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_incomplete_geometry_does_not_publish(self):
        self.loader.return_value.process.return_value = dict(frames=2)
        with self.assertRaisesRegex(ValueError, "geometry"):
            self.prepare(self.run_dir, self.output)
        self.assertFalse(self.output.exists())
