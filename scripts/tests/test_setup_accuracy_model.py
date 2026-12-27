"""The checkpoint installer accepts only the pinned source and digest."""

import hashlib
import io
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SETUP = runpy.run_path(str(Path(__file__).resolve().parents[1] / "setup-accuracy-model.py"))
ROOT = SETUP["ROOT"]


class PinnedCheckpointTests(unittest.TestCase):
    def test_checkpoint_comes_from_the_model_manifest(self):
        manifest = json.loads((ROOT / "models/model-manifest-yolov8s.json").read_text(encoding="utf-8-sig"))
        target, source_url, expected_sha256 = SETUP["pinned_checkpoint"]("yolov8s")
        self.assertEqual(target, ROOT / "models/weights/candidates/yolov8s.pt")
        self.assertEqual(source_url, manifest["weights"]["source_url"])
        self.assertEqual(expected_sha256, manifest["weights"]["sha256"])

    def test_unexpected_source_is_refused(self):
        manifest = json.loads((ROOT / "models/model-manifest-yolov8s.json").read_text(encoding="utf-8-sig"))
        for source_url in ("http://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8s.pt",
                           "https://example.com/ultralytics/assets/releases/download/v8.3.0/yolov8s.pt",
                           "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8m.pt",
                           "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8s.pt?mirror=1"):
            changed = dict(manifest, weights=dict(manifest["weights"], source_url=source_url))
            with (self.subTest(source_url=source_url),
                  patch.object(Path, "read_text", return_value=json.dumps(changed)),
                  self.assertRaises(SystemExit)):
                SETUP["pinned_checkpoint"]("yolov8s")

    def test_download_is_installed_only_when_the_digest_matches(self):
        content = b"checkpoint"
        with TemporaryDirectory() as directory:
            target = Path(directory) / "weights/yolov8s.pt"
            with patch.dict(SETUP["install_checkpoint"].__globals__, urlopen=lambda *_, **__: io.BytesIO(content)):
                with self.assertRaises(SystemExit):
                    SETUP["install_checkpoint"](target, "https://github.com/pinned", "0" * 64)
                self.assertEqual(list(target.parent.iterdir()), [])
                SETUP["install_checkpoint"](target, "https://github.com/pinned", hashlib.sha256(content).hexdigest())
            self.assertEqual(target.read_bytes(), content)
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_verified_checkpoint_is_not_downloaded_again(self):
        content = b"checkpoint"
        with TemporaryDirectory() as directory:
            target = Path(directory) / "yolov8s.pt"
            target.write_bytes(content)
            with patch.dict(SETUP["install_checkpoint"].__globals__, urlopen=self.fail):
                SETUP["install_checkpoint"](target, "https://github.com/pinned", hashlib.sha256(content).hexdigest())


if __name__ == "__main__":
    unittest.main()
