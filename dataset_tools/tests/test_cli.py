from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

from dataset_tools.lifecycle import LOCK_NAME, inspect_lock

from dataset_tools.tests import DatasetFixture


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = PROJECT_ROOT / "scripts"


class DatasetCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="dataset-cli-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "dataset"
        self.fx = DatasetFixture(self.root)

    def run_script(self, script: str, *args: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(SCRIPTS / script), *args]
        return subprocess.run(command, cwd=PROJECT_ROOT, text=True, capture_output=True,
                              timeout=30, check=False)

    def test_validate_cli_emits_machine_readable_empty_draft_and_never_ready(self) -> None:
        (self.root / "manifest.jsonl").write_bytes(b"")
        (self.root / "split_manifest.jsonl").write_bytes(b"")
        result = self.run_script("validate_training_manifest.py", "--root", str(self.root),
                                 "--allow-empty", "--check-rights", "--check-hashes", "--json")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        report = json.loads(result.stdout)
        self.assertTrue(report["valid"], report)
        self.assertFalse(report["ready_for_training"], report)
        self.assertEqual(report["dataset_state"], "draft")
        self.assertEqual(report["operation"], "validate")

    def test_audit_cli_returns_leakage_report_not_an_exception(self) -> None:
        self.fx.add_asset(1, split="train", group_id="same-vehicle", clip_id="audit-clip-one")
        self.fx.add_asset(2, split="test", group_id="same-vehicle", clip_id="audit-clip-two")
        self.fx.write_assets_and_splits()
        result = self.run_script("audit_training_splits.py", "--root", str(self.root),
                                 "--group-by", "session", "--no-cross-group", "--no-cross-clip", "--json")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        report = json.loads(result.stdout)
        self.assertIn("SPLIT_LEAKAGE", {issue["code"] for issue in report["errors"]})
        self.assertTrue(all(not Path(issue["path"]).is_absolute() for issue in report["errors"] if issue.get("path")))

    def test_freeze_refuses_empty_or_unreviewed_data_without_writing_lock(self) -> None:
        (self.root / "manifest.jsonl").write_bytes(b"")
        (self.root / "split_manifest.jsonl").write_bytes(b"")
        metadata_before = (self.root / "dataset_manifest.json").read_bytes()
        result = self.run_script("freeze_training_dataset.py", "--root", str(self.root), "--json")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report.get("operation"), "freeze_rejected")
        self.assertFalse((self.root / LOCK_NAME).exists())
        self.assertEqual((self.root / "dataset_manifest.json").read_bytes(), metadata_before)

    def test_freeze_publishes_lock_only_for_reviewed_rights_checked_split_coverage(self) -> None:
        self.fx.make_training_coverage()
        result = self.run_script("freeze_training_dataset.py", "--root", str(self.root), "--json")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        report = json.loads(result.stdout)
        self.assertTrue(report["valid"], report)
        self.assertTrue(report["ready_for_training"], report)
        self.assertEqual(report["dataset_state"], "frozen")
        lock_path = self.root / LOCK_NAME
        self.assertTrue(lock_path.is_file())
        original_lock = lock_path.read_bytes()
        self.assertTrue(inspect_lock(self.root)["valid"])

        second = self.run_script("freeze_training_dataset.py", "--root", str(self.root), "--json")
        self.assertNotEqual(second.returncode, 0, second.stdout)
        self.assertEqual(lock_path.read_bytes(), original_lock)

        media = self.root / self.fx.assets[0]["relative_path"]
        media.write_bytes(media.read_bytes() + b"post-freeze alteration")
        compromised = inspect_lock(self.root)
        self.assertTrue(compromised["exists"])
        self.assertFalse(compromised["valid"])
        self.assertEqual(lock_path.read_bytes(), original_lock)

    def test_freeze_rejects_incomplete_p2_attestation_and_does_not_mutate_metadata(self) -> None:
        self.fx.make_training_coverage()
        validation = self.root / "validation" / "export_validation.json"
        attestation = json.loads(validation.read_text(encoding="utf-8"))
        attestation["checks"]["attributes_preserved"] = False
        validation.write_text(json.dumps(attestation), encoding="utf-8")
        metadata_before = (self.root / "dataset_manifest.json").read_bytes()
        result = self.run_script("freeze_training_dataset.py", "--root", str(self.root), "--json")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report.get("operation"), "freeze_rejected")
        self.assertFalse((self.root / LOCK_NAME).exists())
        self.assertEqual((self.root / "dataset_manifest.json").read_bytes(), metadata_before)

    def test_init_rejects_bad_slug_and_outside_root(self) -> None:
        outside = Path(self.temp.name) / "escape" / "bad"
        bad_slug = self.run_script("init_training_dataset.py", "--dataset-version", "../escape",
                                   "--root", str(outside), "--json")
        self.assertNotEqual(bad_slug.returncode, 0)
        self.assertFalse(outside.exists())

        bad_root = self.run_script("init_training_dataset.py", "--dataset-version", "test-valid-slug",
                                   "--root", str(outside), "--json")
        self.assertNotEqual(bad_root.returncode, 0)
        self.assertFalse(outside.exists())

    def test_init_creates_only_empty_draft_and_refuses_overwrite(self) -> None:
        training_base = PROJECT_ROOT / "data" / "training"
        parent_preexisted = training_base.exists()
        training_base.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix="cli-init-test-", dir=training_base) as temporary:
                dataset_version = "test-init-" + uuid.uuid4().hex[:12]
                destination = Path(temporary) / dataset_version
                first = self.run_script("init_training_dataset.py", "--dataset-version", dataset_version,
                                        "--root", str(destination), "--json")
                self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
                report = json.loads(first.stdout)
                self.assertFalse(report["ready_for_training"])
                self.assertEqual(report["dataset_state"], "draft")
                self.assertEqual((destination / "manifest.jsonl").read_bytes(), b"")
                self.assertFalse((destination / "dataset_lock.json").exists())

                metadata_before = (destination / "dataset_manifest.json").read_bytes()
                again = self.run_script("init_training_dataset.py", "--dataset-version", dataset_version,
                                        "--root", str(destination), "--json")
                self.assertNotEqual(again.returncode, 0, again.stdout)
                self.assertEqual((destination / "dataset_manifest.json").read_bytes(), metadata_before)
        finally:
            if not parent_preexisted:
                try:
                    training_base.rmdir()
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
