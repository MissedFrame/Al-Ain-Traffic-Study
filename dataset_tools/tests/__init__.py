"""Synthetic fixtures for dataset_tools.

All media and permission evidence created here are fabricated test bytes. They
are not footage, licenses, consent, or proof of real-world rights.
"""

from __future__ import annotations

from datetime import date
import hashlib
import json
from pathlib import Path
from typing import Any


TEST_TODAY = date(2026, 11, 7)
DATASET_VERSION = "synthetic-test-study-v1"
TAXONOMY_VERSION = "synthetic-taxonomy-v1"
PERMISSION_ID = "synthetic-permission-only-not-real"
CLASSES = ("LV", "MV", "HV", "MC")
GENERIC_LABELS = ("person", "bicycle", "car", "motorcycle", "bus", "truck")
HUMAN_LABEL_STATUSES = (
    "draft", "annotated", "reviewed", "adjudicated", "unresolved", "not_applicable"
)
PURPOSES = ("annotation", "training", "validation", "evaluation")
SPLITS = ("train", "validation", "test")
CLASS_GENERIC_LABEL = {"LV": "car", "MV": "bus", "HV": "truck", "MC": "motorcycle"}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                        allow_nan=False) + "\n").encode("utf-8")


def write_json(path: Path, value: Any) -> bytes:
    data = json_bytes(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> bytes:
    data = b"".join(json_bytes(row) for row in rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


class DatasetFixture:
    """Build isolated, synthetic dataset roots accepted by the P1 contract."""

    def __init__(self, root: Path, *, intended_use: str = "research") -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.intended_use = intended_use
        self.assets: list[dict[str, Any]] = []
        self.splits: list[dict[str, Any]] = []
        self.crops: list[dict[str, Any]] = []
        self._write_evidence()
        self.write_taxonomy()
        self.write_permission()
        self.write_metadata()

    def _write_evidence(self) -> None:
        # Explicitly fabricated. Never use this content to establish permission.
        path = self.root / "evidence" / "TEST_ONLY_not_a_rights_record.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"SYNTHETIC TEST FIXTURE ONLY; NOT A LICENSE OR AUTHORIZATION.\n")
        self.evidence_relative_path = "evidence/TEST_ONLY_not_a_rights_record.txt"
        self.evidence_sha256 = sha256_bytes(path.read_bytes())

    def taxonomy(self) -> dict[str, Any]:
        names = {"LV": "Light vehicle", "MV": "Medium vehicle",
                 "HV": "Heavy vehicle", "MC": "Motorcycle"}
        examples = {
            "LV": ["passenger car", "sedan", "SUV", "small pickup"],
            "MV": ["van", "minibus", "small delivery vehicle"],
            "HV": ["truck", "trailer", "tanker", "large bus"],
            "MC": ["motorbike", "scooter"],
        }
        return {
            "schema_version": 1,
            "version": TAXONOMY_VERSION,
            "status": "draft",
            "source_refs": [],
            "generic_labels": list(GENERIC_LABELS),
            "human_label_statuses": list(HUMAN_LABEL_STATUSES),
            "ambiguity_reasons": [
                "taxonomy_boundary", "insufficient_visual_evidence", "unfamiliar_body_type",
                "occlusion", "truncation", "blur", "identity_conflict", "generic_label_mismatch",
            ],
            "classes": [
                {"code": code, "name": names[code], "description": f"Synthetic {code} fixture",
                 "examples": examples[code]}
                for code in CLASSES
            ],
        }

    def write_taxonomy(self, *, raw: bytes | None = None) -> bytes:
        path = self.root / "taxonomy.json"
        data = raw if raw is not None else json_bytes(self.taxonomy())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.taxonomy_sha256 = sha256_bytes(data)
        return data

    def permission(self, **overrides: Any) -> dict[str, Any]:
        row: dict[str, Any] = {
            "source_permission_id": PERMISSION_ID,
            "status": "approved",
            "permitted_purposes": list(PURPOSES),
            "intended_uses": [self.intended_use],
            "approved_by": "SYNTHETIC TEST FIXTURE ONLY",
            "approved_at": "2026-11-07T12:00:00Z",
            "evidence_relative_path": self.evidence_relative_path,
            "evidence_sha256": self.evidence_sha256,
            "expires_at": None,
            "retention_review_at": "2027-11-07",
        }
        row.update(overrides)
        return row

    def write_permission(self, **overrides: Any) -> bytes:
        row = self.permission(**overrides)
        return write_jsonl(self.root / "permissions.jsonl", [row])

    def metadata(self, **overrides: Any) -> dict[str, Any]:
        row: dict[str, Any] = {
            "schema_version": 1,
            "dataset_version": DATASET_VERSION,
            "taxonomy_version": TAXONOMY_VERSION,
            "taxonomy_sha256": self.taxonomy_sha256,
            "state": "draft",
            "intended_use": self.intended_use,
            "created_at": "2026-11-07T12:00:00+04:00",
            "description": "Synthetic test fixture; contains no real footage or rights evidence.",
        }
        row.update(overrides)
        return row

    def write_metadata(self, **overrides: Any) -> bytes:
        return write_json(self.root / "dataset_manifest.json", self.metadata(**overrides))

    def add_asset(
        self,
        index: int,
        *,
        study_class: str = "LV",
        split: str = "train",
        group_id: str | None = None,
        clip_id: str | None = None,
        capture_session_id: str | None = None,
        observed_label: str | None = None,
        human_label_status: str = "reviewed",
        content: bytes | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        asset_id = f"synthetic-asset-{index:03d}"
        group_id = group_id or f"synthetic-vehicle-{index:03d}"
        clip_id = clip_id or f"synthetic-clip-{index:03d}"
        capture_session_id = capture_session_id or f"synthetic-session-{index:03d}"
        content = content if content is not None else f"SYNTHETIC MEDIA BYTES {index}\n".encode()
        relative_path = f"media/{asset_id}.bin"
        media_path = self.root / relative_path
        media_path.parent.mkdir(parents=True, exist_ok=True)
        media_path.write_bytes(content)
        media_hash = sha256_bytes(content)
        crop_id = f"synthetic-crop-{index:03d}"
        task_id = f"synthetic-task-{index:03d}"
        track_id = f"synthetic-cvat-track-{index:03d}"
        observed_label = observed_label or CLASS_GENERIC_LABEL.get(study_class, "car")
        asset = {
            "schema_version": 1,
            "dataset_version": DATASET_VERSION,
            "media_asset_id": asset_id,
            "relative_path": relative_path,
            "sha256": media_hash,
            "source_kind": "other_cleared_source",
            "source_permission_id": PERMISSION_ID,
            "permitted_purposes": list(PURPOSES),
            "site_id": "synthetic-site-01",
            "camera_id": "synthetic-camera-01",
            "capture_session_id": capture_session_id,
            "clip_id": clip_id,
            "captured_at_utc": "2026-11-07T08:00:00Z",
            "width": 1280,
            "height": 720,
            "fps": 30.0,
            "retention_review_at": "2027-11-07",
        }
        split_row = {
            "dataset_version": DATASET_VERSION,
            "physical_vehicle_group_id": group_id,
            "site_id": "synthetic-site-01",
            "capture_session_id": capture_session_id,
            "clip_id": clip_id,
            "cvat_task_id": task_id,
            "cvat_track_ids": [track_id],
            "split": split,
            "grouping_basis": "same_vehicle_reviewed",
            "taxonomy_version": TAXONOMY_VERSION,
        }
        crop = {
            "dataset_version": DATASET_VERSION,
            "taxonomy_version": TAXONOMY_VERSION,
            "media_asset_id": asset_id,
            "media_sha256": media_hash,
            "source_permission_id": PERMISSION_ID,
            "site_id": "synthetic-site-01",
            "capture_session_id": capture_session_id,
            "clip_id": clip_id,
            "physical_vehicle_group_id": group_id,
            "cvat_task_id": task_id,
            "cvat_track_id": track_id,
            "frame_id": 15 + index,
            "timestamp_ms": 500 + index * 100,
            "bbox_xyxy_pixels": [100, 100, 500, 400],
            "observed_label": observed_label,
            "study_class": study_class,
            "human_label_status": human_label_status,
            "visual_subtype": None,
            "visibility": "clear",
            "truncation": "none",
            "ambiguity_reason": None,
            "split": split,
            "review_record_id": f"synthetic-review-{index:03d}",
        }
        self.assets.append(asset)
        self.splits.append(split_row)
        self.crops.append(crop)
        return asset, split_row, crop

    def write_assets_and_splits(self) -> None:
        write_jsonl(self.root / "manifest.jsonl", self.assets)
        write_jsonl(self.root / "split_manifest.jsonl", self.splits)

    def write_review_artifacts(self) -> None:
        """Write fabricated P2 artifacts and attestation for validator tests only."""
        cvat = b'<?xml version="1.0"?><annotations><!-- TEST ONLY --> </annotations>\n'
        (self.root / "annotations").mkdir(parents=True, exist_ok=True)
        (self.root / "annotations" / "cvat_video.xml").write_bytes(cvat)
        adjudication = [
            {"dataset_version": DATASET_VERSION,
             "taxonomy_version": TAXONOMY_VERSION,
             "review_record_id": crop["review_record_id"],
             "human_label_status": crop["human_label_status"],
             "study_class": crop["study_class"],
             "source": "synthetic-test-fixture-only"}
            for crop in self.crops
        ]
        write_jsonl(self.root / "annotations" / "adjudication.jsonl", adjudication)
        write_jsonl(self.root / "exports" / "track_crops.jsonl", self.crops)
        files = (
            "annotations/cvat_video.xml",
            "annotations/adjudication.jsonl",
            "exports/track_crops.jsonl",
        )
        attestation = {
            "schema_version": 1,
            "dataset_version": DATASET_VERSION,
            "status": "passed",
            "reviewed_by": "SYNTHETIC TEST FIXTURE ONLY",
            "reviewed_at": "2026-11-07T12:00:00Z",
            "artifact_hashes": {
                name: sha256_bytes((self.root / name).read_bytes()) for name in files
            },
            "checks": {
                "native_export_reviewed": True,
                "attributes_preserved": True,
                "split_references_valid": True,
                "crop_bounds_verified": True,
                "unresolved_examples_preserved": True,
            },
        }
        write_json(self.root / "validation" / "export_validation.json", attestation)

    def make_training_coverage(self) -> None:
        """Create minimum structural 4-class x 3-split coverage (test bytes only)."""
        index = 0
        for split in SPLITS:
            for study_class in CLASSES:
                index += 1
                observed = CLASS_GENERIC_LABEL[study_class]
                # Exercise the allowed generic-model/human-study disagreement.
                if split == "test" and study_class == "MC":
                    observed = "bicycle"
                status = "adjudicated" if split == "validation" else "reviewed"
                self.add_asset(index, study_class=study_class, split=split,
                               observed_label=observed, human_label_status=status)
        self.write_assets_and_splits()
        self.write_review_artifacts()

