from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dataset_tools.paths import safe_file
from dataset_tools.validation import validate_dataset

from dataset_tools.tests import DatasetFixture, TEST_TODAY, write_jsonl


class DatasetValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="dataset-validator-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "dataset"
        self.fx = DatasetFixture(self.root)

    def report(self, **kwargs):
        return validate_dataset(self.root, today=TEST_TODAY, **kwargs)

    @staticmethod
    def codes(report: dict) -> set[str]:
        return {item["code"] for item in report["errors"]}

    def assert_code(self, report: dict, code: str) -> None:
        self.assertIn(code, self.codes(report), report)

    def add_minimal_asset(self, **kwargs) -> None:
        self.fx.add_asset(1, **kwargs)
        self.fx.write_assets_and_splits()

    def test_valid_synthetic_draft_is_not_training_ready_without_lock(self) -> None:
        self.add_minimal_asset()
        report = self.report()

        self.assertTrue(report["valid"], report)
        self.assertFalse(report["ready_for_training"], report)
        self.assertEqual(report["dataset_state"], "draft")
        self.assertEqual(report["dataset_version"], "synthetic-test-study-v1")
        self.assertEqual(report["taxonomy_version"], "synthetic-taxonomy-v1")
        self.assertFalse(report["checks_complete"])  # reviewed inputs are not required in draft validation
        self.assertEqual(report["errors"], [])
        # The evidence bytes are deliberately fake; validation mechanics do not
        # turn a test fixture into an authorization record.
        evidence = (self.root / "evidence" / "TEST_ONLY_not_a_rights_record.txt").read_text()
        self.assertIn("NOT A LICENSE OR AUTHORIZATION", evidence)

    def test_missing_manifest_is_an_error_even_with_allow_empty(self) -> None:
        report = self.report(allow_empty=True)
        self.assertFalse(report["valid"])
        self.assert_code(report, "MANIFEST_MISSING")

    def test_empty_manifest_is_only_a_valid_draft_when_explicitly_allowed(self) -> None:
        (self.root / "manifest.jsonl").write_bytes(b"")
        (self.root / "split_manifest.jsonl").write_bytes(b"")

        disallowed = self.report(allow_empty=False)
        self.assertFalse(disallowed["valid"])
        self.assert_code(disallowed, "DATASET_EMPTY")

        allowed = self.report(allow_empty=True)
        self.assertTrue(allowed["valid"], allowed)
        self.assertFalse(allowed["ready_for_training"])
        self.assertEqual(allowed["dataset_state"], "draft")
        self.assertIn("DATASET_EMPTY", {warning["code"] for warning in allowed["warnings"]})

    def test_disabling_hash_or_rights_checks_never_reports_training_ready(self) -> None:
        self.add_minimal_asset()
        hash_skipped = self.report(check_hashes=False)
        rights_skipped = self.report(check_rights=False)
        self.assertFalse(hash_skipped["ready_for_training"])
        self.assertFalse(rights_skipped["ready_for_training"])
        self.assertFalse(hash_skipped["checks_complete"])
        self.assertFalse(rights_skipped["checks_complete"])

    def test_changed_media_bytes_fail_content_hash_validation(self) -> None:
        self.add_minimal_asset()
        media = self.root / self.fx.assets[0]["relative_path"]
        media.write_bytes(media.read_bytes() + b"changed")
        report = self.report()
        self.assertFalse(report["valid"])
        self.assert_code(report, "ASSET_HASH_MISMATCH")

    def test_taxonomy_hash_mismatch_is_reported(self) -> None:
        self.add_minimal_asset()
        with (self.root / "taxonomy.json").open("ab") as stream:
            stream.write(b" ")
        report = self.report()
        self.assert_code(report, "TAXONOMY_HASH_MISMATCH")

    def test_unsafe_manifest_paths_are_rejected(self) -> None:
        unsafe = (
            "../outside.bin",
            "media/../../outside.bin",
            r"C:\outside.bin",
            r"\\server\share\video.bin",
            "media/file.bin:alternate-stream",
            "media/CON.txt",
        )
        for relative_path in unsafe:
            with self.subTest(relative_path=relative_path):
                self.fx.assets.clear()
                self.fx.splits.clear()
                self.fx.crops.clear()
                self.add_minimal_asset()
                self.fx.assets[0]["relative_path"] = relative_path
                write_jsonl(self.root / "manifest.jsonl", self.fx.assets)
                report = self.report()
                self.assert_code(report, "PATH_UNSAFE")

    def test_case_insensitive_duplicate_asset_paths_are_rejected(self) -> None:
        self.fx.add_asset(1)
        duplicate = dict(self.fx.assets[0])
        duplicate["media_asset_id"] = "synthetic-asset-case-duplicate"
        duplicate["relative_path"] = duplicate["relative_path"].upper()
        self.fx.assets.append(duplicate)
        self.fx.splits.append({**self.fx.splits[0], "physical_vehicle_group_id": "group-duplicate",
                               "clip_id": "clip-duplicate", "capture_session_id": "session-duplicate"})
        write_jsonl(self.root / "manifest.jsonl", self.fx.assets)
        write_jsonl(self.root / "split_manifest.jsonl", self.fx.splits)
        report = self.report()
        self.assert_code(report, "ASSET_PATH_DUPLICATE")

    def test_duplicate_content_same_split_is_warning_but_cross_split_is_error(self) -> None:
        duplicate_bytes = b"SYNTHETIC IDENTICAL CONTENT; TEST ONLY"
        self.fx.add_asset(1, split="train", content=duplicate_bytes)
        self.fx.add_asset(2, split="train", content=duplicate_bytes)
        self.fx.write_assets_and_splits()
        same_split = self.report()
        self.assertTrue(same_split["valid"], same_split)
        self.assertIn("ASSET_CONTENT_DUPLICATE", {warning["code"] for warning in same_split["warnings"]})

        self.fx.splits[1]["split"] = "test"
        self.fx.crops.clear()
        write_jsonl(self.root / "split_manifest.jsonl", self.fx.splits)
        cross_split = self.report()
        self.assert_code(cross_split, "ASSET_CONTENT_DUPLICATE")

    def test_permission_status_and_purpose_gates(self) -> None:
        cases = (
            ({"status": "pending"}, "PERMISSION_NOT_APPROVED"),
            ({"status": "rejected"}, "PERMISSION_NOT_APPROVED"),
            ({"permitted_purposes": []}, "PERMISSION_PURPOSE_MISSING"),
            ({"intended_uses": ["research"]}, "PERMISSION_INTENDED_USE_DENIED"),
        )
        self.add_minimal_asset()
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                self.fx.write_permission(**overrides)
                self.fx.write_metadata(intended_use=("commercial" if "intended_uses" in overrides else "research"))
                self.assert_code(self.report(), expected)

    def test_permission_expiry_and_retention_are_inclusive_on_today(self) -> None:
        self.add_minimal_asset()
        self.fx.write_permission(expires_at="2026-11-07", retention_review_at="2026-11-07")
        today_allowed = self.report()
        self.assertNotIn("PERMISSION_EXPIRED", self.codes(today_allowed))
        self.assertNotIn("PERMISSION_RETENTION_EXPIRED", self.codes(today_allowed))

        self.fx.write_permission(expires_at="2026-11-06")
        self.assert_code(self.report(), "PERMISSION_EXPIRED")
        self.fx.write_permission(expires_at=None, retention_review_at="2026-11-06")
        self.assert_code(self.report(), "PERMISSION_RETENTION_EXPIRED")

    def test_approved_permission_requires_existing_matching_evidence_hash(self) -> None:
        self.add_minimal_asset()
        self.fx.write_permission(evidence_sha256="0" * 64)
        self.assert_code(self.report(), "EVIDENCE_HASH_MISMATCH")
        self.fx.write_permission(evidence_relative_path="../outside.txt")
        self.assert_code(self.report(), "PATH_UNSAFE")

    def test_orphan_split_reference_and_cross_split_group_or_clip_are_reported(self) -> None:
        self.fx.add_asset(1, split="train", group_id="same-vehicle", clip_id="clip-one")
        self.fx.add_asset(2, split="test", group_id="same-vehicle", clip_id="clip-two")
        self.fx.splits.append({
            "dataset_version": "synthetic-test-study-v1",
            "physical_vehicle_group_id": "missing-vehicle",
            "site_id": "synthetic-site-01",
            "capture_session_id": "missing-session",
            "clip_id": "missing-clip",
            "cvat_task_id": "missing-task",
            "cvat_track_ids": ["missing-track"],
            "split": "validation",
            "grouping_basis": "same_clip_conservative",
            "taxonomy_version": "synthetic-taxonomy-v1",
        })
        self.fx.write_assets_and_splits()
        report = self.report()
        self.assert_code(report, "SPLIT_LEAKAGE")
        self.assert_code(report, "SPLIT_ORPHAN_REFERENCE")

    def test_duplicate_json_keys_and_nonstandard_nan_are_rejected_without_crashing(self) -> None:
        self.add_minimal_asset()
        metadata = self.fx.metadata()
        encoded = json.dumps(metadata, separators=(",", ":"))
        duplicate_key = encoded.replace('"schema_version":1', '"schema_version":1,"schema_version":1', 1)
        (self.root / "dataset_manifest.json").write_text(duplicate_key, encoding="utf-8")
        duplicate_report = self.report()
        self.assert_code(duplicate_report, "JSON_INVALID")

        self.fx.write_metadata()
        malformed_row = dict(self.fx.assets[0])
        malformed_row["fps"] = float("nan")
        row = json.dumps(malformed_row, allow_nan=True, separators=(",", ":")) + "\n"
        (self.root / "manifest.jsonl").write_text(row, encoding="utf-8")
        nan_report = self.report()
        self.assertTrue({"JSON_INVALID", "JSONL_INVALID", "MANIFEST_INVALID"} & self.codes(nan_report))

    def test_schema_rejects_bool_where_integer_is_required(self) -> None:
        self.add_minimal_asset()
        self.fx.assets[0]["width"] = True
        write_jsonl(self.root / "manifest.jsonl", self.fx.assets)
        report = self.report()
        self.assert_code(report, "MANIFEST_INVALID")

    def test_schema_version_is_exact_integer_not_bool_or_float(self) -> None:
        self.add_minimal_asset()
        paths = {
            "metadata": self.root / "dataset_manifest.json",
            "taxonomy": self.root / "taxonomy.json",
            "manifest": self.root / "manifest.jsonl",
        }
        pristine = {name: path.read_bytes() for name, path in paths.items()}
        expected = {
            "metadata": "DATASET_METADATA_INVALID",
            "taxonomy": "TAXONOMY_INVALID",
            "manifest": "MANIFEST_INVALID",
        }
        for family, path in paths.items():
            base = (json.loads(pristine[family].splitlines()[0]) if family == "manifest"
                    else json.loads(pristine[family]))
            for bad_value in (True, 1.0):
                with self.subTest(family=family, bad_value=bad_value):
                    for name, reset_path in paths.items():
                        reset_path.write_bytes(pristine[name])
                    row = dict(base)
                    row["schema_version"] = bad_value
                    if family == "manifest":
                        write_jsonl(path, [row])
                    else:
                        from dataset_tools.tests import write_json
                        write_json(path, row)
                    self.assert_code(self.report(), expected[family])

    def test_deeply_nested_json_fails_as_a_report_not_an_uncaught_exception(self) -> None:
        self.add_minimal_asset()
        deeply_nested = "[" * 1500 + "0" + "]" * 1500
        (self.root / "dataset_manifest.json").write_text(
            '{"schema_version":1,"extra":' + deeply_nested + "}", encoding="utf-8"
        )
        report = self.report()
        self.assertFalse(report["valid"])
        self.assertTrue(self.codes(report))

    def test_oversized_jsonl_line_is_rejected_with_bounded_limit(self) -> None:
        self.add_minimal_asset()
        (self.root / "manifest.jsonl").write_bytes(b"{\"pad\":\"" + b"x" * 128 + b"\"}\n")
        with patch("dataset_tools.validation.MAX_JSONL_LINE_BYTES", 32):
            report = self.report()
        self.assert_code(report, "JSONL_INVALID")
        self.assertFalse(report["ready_for_training"])

    def test_jsonl_record_cap_stops_large_row_count(self) -> None:
        self.fx.add_asset(1)
        self.fx.add_asset(2)
        self.fx.write_assets_and_splits()
        with patch("dataset_tools.validation.MAX_JSONL_RECORDS", 1):
            report = self.report()
        self.assert_code(report, "INPUT_TOO_LARGE")
        self.assertFalse(report["ready_for_training"])

    def test_issue_output_is_capped_without_losing_total_error_count(self) -> None:
        self.add_minimal_asset()
        self.fx.assets[0]["width"] = 0
        write_jsonl(self.root / "manifest.jsonl", [self.fx.assets[0]] * 10)
        with patch("dataset_tools.validation.MAX_ISSUES", 3):
            report = self.report()
        self.assertTrue(report["issues_truncated"])
        self.assertGreater(report["error_count"], len(report["errors"]))
        self.assertLessEqual(len(report["errors"]), 3)

    def test_reviewed_crop_training_rows_require_approved_human_state_and_class(self) -> None:
        self.fx.make_training_coverage()
        # The test MC row intentionally has a generic `bicycle` model label;
        # human study-class adjudication remains MC and must not be remapped.
        crops = [json.loads(line) for line in (self.root / "exports" / "track_crops.jsonl").read_text().splitlines()]
        mc = next(row for row in crops if row["study_class"] == "MC" and row["split"] == "test")
        self.assertEqual(mc["observed_label"], "bicycle")
        self.assertEqual(mc["study_class"], "MC")
        report = self.report(require_reviewed=True)
        self.assertTrue(report["valid"], report)
        self.assertFalse(report["ready_for_training"], report)  # no immutable dataset lock yet

        mc["human_label_status"] = "unresolved"
        mc["study_class"] = None
        write_jsonl(self.root / "exports" / "track_crops.jsonl", crops)
        # Update the P2 attestation hash so this specifically exercises label
        # eligibility rather than a stale-export hash.
        attestation_path = self.root / "validation" / "export_validation.json"
        attestation = json.loads(attestation_path.read_text())
        attestation["artifact_hashes"]["exports/track_crops.jsonl"] = __import__("hashlib").sha256(
            (self.root / "exports" / "track_crops.jsonl").read_bytes()
        ).hexdigest()
        from dataset_tools.tests import write_json
        write_json(attestation_path, attestation)
        unresolved = self.report(require_reviewed=True)
        self.assertFalse(unresolved["ready_for_training"])

    def test_human_not_applicable_cannot_carry_a_study_class(self) -> None:
        self.fx.make_training_coverage()
        crops = [json.loads(line) for line in (self.root / "exports" / "track_crops.jsonl").read_text().splitlines()]
        crops[0]["human_label_status"] = "not_applicable"
        crops[0]["observed_label"] = "person"
        crops[0]["study_class"] = "LV"
        write_jsonl(self.root / "exports" / "track_crops.jsonl", crops)
        from dataset_tools.tests import write_json
        attestation_path = self.root / "validation" / "export_validation.json"
        attestation = json.loads(attestation_path.read_text())
        attestation["artifact_hashes"]["exports/track_crops.jsonl"] = __import__("hashlib").sha256(
            (self.root / "exports" / "track_crops.jsonl").read_bytes()
        ).hexdigest()
        write_json(attestation_path, attestation)
        report = self.report(require_reviewed=True)
        self.assertIn("REVIEW_DATA_INVALID", self.codes(report))

    def test_reviewed_crop_cannot_pass_with_an_empty_adjudication_file(self) -> None:
        self.fx.make_training_coverage()
        write_jsonl(self.root / "annotations" / "adjudication.jsonl", [])
        from dataset_tools.tests import write_json
        attestation_path = self.root / "validation" / "export_validation.json"
        attestation = json.loads(attestation_path.read_text())
        attestation["artifact_hashes"]["annotations/adjudication.jsonl"] = __import__("hashlib").sha256(
            (self.root / "annotations" / "adjudication.jsonl").read_bytes()
        ).hexdigest()
        write_json(attestation_path, attestation)
        report = self.report(require_reviewed=True)
        self.assertIn("REVIEW_DATA_INVALID", self.codes(report))
        self.assertFalse(report["ready_for_training"])

    def test_zero_crop_timestamp_is_valid_and_huge_integer_bbox_fails_closed(self) -> None:
        self.fx.make_training_coverage()
        from dataset_tools.tests import write_json
        crop_path = self.root / "exports" / "track_crops.jsonl"
        crops = [json.loads(line) for line in crop_path.read_text().splitlines()]
        crops[0]["timestamp_ms"] = 0
        write_jsonl(crop_path, crops)
        attestation_path = self.root / "validation" / "export_validation.json"
        attestation = json.loads(attestation_path.read_text())
        import hashlib
        attestation["artifact_hashes"]["exports/track_crops.jsonl"] = hashlib.sha256(crop_path.read_bytes()).hexdigest()
        write_json(attestation_path, attestation)
        valid_zero = self.report(require_reviewed=True)
        self.assertTrue(valid_zero["valid"], valid_zero)
        self.assertFalse(valid_zero["ready_for_training"])

        crops[0]["bbox_xyxy_pixels"] = [1, 1, 10**1000, 400]
        write_jsonl(crop_path, crops)
        attestation["artifact_hashes"]["exports/track_crops.jsonl"] = hashlib.sha256(crop_path.read_bytes()).hexdigest()
        write_json(attestation_path, attestation)
        huge_box = self.report(require_reviewed=True)
        self.assertIn("REVIEW_DATA_INVALID", self.codes(huge_box))
        self.assertFalse(huge_box["ready_for_training"])

    def test_missing_split_file_is_not_treated_as_an_empty_valid_split(self) -> None:
        self.add_minimal_asset()
        (self.root / "split_manifest.jsonl").unlink()
        report = self.report(allow_empty=True)
        self.assert_code(report, "SPLIT_MISSING")

    def test_public_validator_never_throws_on_adversarial_required_field_types(self) -> None:
        """Public input boundaries return a report, not unhandled TypeError/OverflowError."""
        self.add_minimal_asset()
        metadata_path = self.root / "dataset_manifest.json"
        taxonomy_path = self.root / "taxonomy.json"
        permissions_path = self.root / "permissions.jsonl"
        manifest_path = self.root / "manifest.jsonl"
        split_path = self.root / "split_manifest.jsonl"
        pristine = {
            metadata_path: metadata_path.read_bytes(),
            taxonomy_path: taxonomy_path.read_bytes(),
            permissions_path: permissions_path.read_bytes(),
            manifest_path: manifest_path.read_bytes(),
            split_path: split_path.read_bytes(),
        }
        cases = [
            ("metadata", "schema_version", []),
            ("metadata", "dataset_version", {}),
            ("metadata", "taxonomy_version", True),
            ("metadata", "taxonomy_sha256", 10**1000),
            ("metadata", "state", []),
            ("metadata", "intended_use", {}),
            ("metadata", "created_at", True),
            ("taxonomy", "version", []),
            ("taxonomy", "status", {}),
            ("taxonomy", "source_refs", True),
            ("taxonomy", "generic_labels", 10**1000),
            ("permissions", "source_permission_id", []),
            ("permissions", "status", {}),
            ("permissions", "permitted_purposes", True),
            ("permissions", "intended_uses", 10**1000),
            ("permissions", "approved_by", []),
            ("permissions", "approved_at", {}),
            ("permissions", "evidence_relative_path", True),
            ("manifest", "media_asset_id", []),
            ("manifest", "relative_path", {}),
            ("manifest", "source_kind", []),
            ("manifest", "permitted_purposes", {}),
            ("manifest", "site_id", True),
            ("manifest", "width", 10**1000),
            ("manifest", "height", []),
            ("manifest", "fps", {}),
            ("split", "physical_vehicle_group_id", []),
            ("split", "split", {}),
            ("split", "cvat_track_ids", True),
        ]
        paths = {
            "metadata": metadata_path,
            "taxonomy": taxonomy_path,
            "permissions": permissions_path,
            "manifest": manifest_path,
            "split": split_path,
        }
        base_rows = {
            "metadata": json.loads(pristine[metadata_path]),
            "taxonomy": json.loads(pristine[taxonomy_path]),
            "permissions": json.loads(pristine[permissions_path].splitlines()[0]),
            "manifest": json.loads(pristine[manifest_path].splitlines()[0]),
            "split": json.loads(pristine[split_path].splitlines()[0]),
        }

        for family, field, bad_value in cases:
            with self.subTest(family=family, field=field, type=type(bad_value).__name__):
                for path, data in pristine.items():
                    path.write_bytes(data)
                row = dict(base_rows[family])
                row[field] = bad_value
                target = paths[family]
                if family in {"permissions", "manifest", "split"}:
                    write_jsonl(target, [row])
                else:
                    from dataset_tools.tests import write_json
                    write_json(target, row)
                report = self.report()
                self.assertFalse(report["ready_for_training"], report)
                self.assertIsInstance(report["errors"], list)


class SafePathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="dataset-path-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "root"
        self.root.mkdir()
        (self.root / "media").mkdir()
        (self.root / "media" / "ok.bin").write_bytes(b"inside")

    def test_safe_relative_file_resolves_inside_root(self) -> None:
        result = safe_file(self.root, "media/ok.bin")
        self.assertEqual(result.resolve(), (self.root / "media" / "ok.bin").resolve())

    def test_traversal_absolute_unc_ads_and_reserved_paths_are_rejected(self) -> None:
        paths = (
            "../outside.bin", "media/../../outside.bin", r"C:\outside.bin",
            r"\\server\share\file.bin", "media/a.bin:stream", "media/CON",
            "media/../outside.bin", "", ".",
        )
        for candidate in paths:
            with self.subTest(candidate=candidate):
                with self.assertRaises((ValueError, OSError)):
                    safe_file(self.root, candidate)

    def test_symlink_escape_is_rejected_when_platform_allows_creation(self) -> None:
        outside = Path(self.temp.name) / "outside.bin"
        outside.write_bytes(b"outside")
        link = self.root / "media" / "escape.bin"
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"platform does not permit creating a symlink: {exc}")
        with self.assertRaises((ValueError, OSError)):
            safe_file(self.root, "media/escape.bin")

    def test_windows_directory_junction_escape_is_rejected_and_target_is_untouched(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction test requires Windows")
        outside = Path(self.temp.name) / "outside-directory"
        outside.mkdir()
        sentinel = outside / "sentinel.bin"
        sentinel.write_bytes(b"outside target must remain unchanged")
        before = sentinel.read_bytes()
        junction = self.root / "media" / "junction"
        # Both paths are generated within this test's private temp directory;
        # use cmd only for mklink, never for cleanup or path enumeration.
        command = f'cmd.exe /d /c mklink /J "{junction}" "{outside}"'
        created = subprocess.run(command, shell=False, text=True, capture_output=True,
                                 timeout=10, check=False)
        if created.returncode != 0:
            self.skipTest(f"could not create test junction: {created.stderr or created.stdout}")
        try:
            with self.assertRaises((ValueError, OSError)):
                safe_file(self.root, "media/junction/sentinel.bin")
            resolved = junction.resolve(strict=True)
            self.assertEqual(resolved, outside.resolve())
        finally:
            # Remove only the junction entry, never the target directory.
            if junction.exists() or getattr(junction, "is_junction", lambda: False)():
                self.assertEqual(junction.resolve(strict=True), outside.resolve())
                junction.rmdir()
            self.assertEqual(sentinel.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
