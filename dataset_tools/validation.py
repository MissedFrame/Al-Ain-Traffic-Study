"""Deterministic, read-only validation for private traffic datasets.

The validator checks the local dataset contract. It does not determine whether
permission evidence is legally sufficient, whether annotations are correct, or
whether a model is accurate.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .paths import safe_file


SCHEMA_VERSION = 1
GENERIC_LABELS = frozenset({"person", "bicycle", "car", "motorcycle", "bus", "truck"})
STUDY_CLASSES = frozenset({"LV", "MV", "HV", "MC"})
HUMAN_LABEL_STATUSES = frozenset(
    {"draft", "annotated", "reviewed", "adjudicated", "unresolved", "not_applicable"}
)
PERMITTED_PURPOSES = frozenset({"annotation", "training", "validation", "evaluation"})
INTENDED_USES = frozenset({"research", "commercial"})
SPLITS = frozenset({"train", "validation", "test"})
GROUPING_BASES = frozenset({"same_vehicle_reviewed", "same_clip_conservative"})

MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_JSONL_BYTES = 64 * 1024 * 1024
MAX_JSONL_LINE_BYTES = 1024 * 1024
MAX_JSONL_RECORDS = 100_000
MAX_ISSUES = 200
HASH_CHUNK_BYTES = 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,126}[a-z0-9])?$|^[a-z0-9]$")
_META_KEYS = frozenset({"schema_version", "dataset_version", "taxonomy_version", "taxonomy_sha256",
                       "state", "intended_use", "created_at", "description"})
_TAXONOMY_KEYS = frozenset({"schema_version", "version", "name", "status", "source_refs",
                            "classes", "generic_labels", "human_label_statuses", "ambiguity_reasons"})
_PERMISSION_KEYS = frozenset({"source_permission_id", "status", "permitted_purposes", "intended_uses",
                               "approved_by", "approved_at", "evidence_relative_path", "evidence_sha256",
                               "expires_at", "retention_review_at"})
_MANIFEST_KEYS = frozenset({"schema_version", "dataset_version", "media_asset_id", "relative_path", "sha256",
                            "source_kind", "source_permission_id", "permitted_purposes", "site_id", "camera_id",
                            "capture_session_id", "clip_id", "captured_at_utc", "width", "height", "fps",
                            "retention_review_at"})
_SPLIT_KEYS = frozenset({"dataset_version", "physical_vehicle_group_id", "site_id", "capture_session_id",
                         "clip_id", "cvat_task_id", "cvat_track_ids", "split", "grouping_basis", "taxonomy_version"})
_CROP_KEYS = frozenset({"dataset_version", "taxonomy_version", "media_asset_id", "media_sha256",
                        "source_permission_id", "site_id", "capture_session_id", "clip_id",
                        "physical_vehicle_group_id", "cvat_task_id", "cvat_track_id", "frame_id",
                        "timestamp_ms", "bbox_xyxy_pixels", "observed_label", "study_class",
                        "human_label_status", "visual_subtype", "visibility", "truncation",
                        "ambiguity_reason", "split", "review_record_id"})


class _DuplicateKeyError(ValueError):
    pass


class _NonFiniteJSONError(ValueError):
    pass


class _FileChangedError(OSError):
    pass


def _pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise _NonFiniteJSONError(f"non-standard JSON number: {value}")


def _check_finite_tree(value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise _NonFiniteJSONError("non-finite JSON number")
    if isinstance(value, dict):
        for child in value.values():
            _check_finite_tree(child)
    elif isinstance(value, list):
        for child in value:
            _check_finite_tree(child)


def _strict_loads(text: str) -> Any:
    value = json.loads(
        text,
        object_pairs_hook=_pairs_no_duplicates,
        parse_constant=_reject_constant,
    )
    _check_finite_tree(value)
    return value


def strict_json_object(path: Path, *, maximum_bytes: int = MAX_JSON_BYTES) -> dict[str, Any]:
    """Read one bounded JSON object, rejecting duplicate keys and NaN/Infinity."""
    path = Path(path)
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_size > maximum_bytes:
            raise ValueError(f"JSON file exceeds {maximum_bytes} bytes")
        raw = stream.read(before.st_size + 1)
        after = os.fstat(stream.fileno())
    if (len(raw) != before.st_size or
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        raise _FileChangedError("file changed while reading JSON")
    if len(raw) > maximum_bytes:
        raise ValueError(f"JSON file exceeds {maximum_bytes} bytes")
    value = _strict_loads(raw.decode("utf-8", errors="strict"))
    if not isinstance(value, dict):
        raise ValueError("JSON top-level value must be an object")
    return value


def file_sha256(path: Path) -> str:
    """Return a stable lowercase SHA-256 using bounded-memory streaming reads.

    Reject ordinary concurrent mutation during hashing. The dataset freeze
    lifecycle independently re-hashes artifacts before publishing its lock.
    """
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        before = os.fstat(stream.fileno())
        while True:
            block = stream.read(HASH_CHUNK_BYTES)
            if not block:
                break
            digest.update(block)
        after = os.fstat(stream.fileno())
    identity_before = (before.st_dev, before.st_ino, before.st_size,
                       getattr(before, "st_mtime_ns", None), getattr(before, "st_ctime_ns", None))
    identity_after = (after.st_dev, after.st_ino, after.st_size,
                      getattr(after, "st_mtime_ns", None), getattr(after, "st_ctime_ns", None))
    if identity_before != identity_after:
        raise _FileChangedError("file changed while hashing")
    return digest.hexdigest()


class _Collector:
    def __init__(self) -> None:
        self.errors: list[dict[str, Any]] = []
        self.warnings: list[dict[str, Any]] = []
        self.error_count = 0
        self.warning_count = 0
        self.issues_truncated = False

    def _add(self, target: list[dict[str, Any]], code: str, message: str,
             path: str | None, line: int | None) -> None:
        is_error = target is self.errors
        if is_error:
            self.error_count += 1
        else:
            self.warning_count += 1
        if len(target) >= MAX_ISSUES:
            self.issues_truncated = True
            return
        item: dict[str, Any] = {"code": code, "message": message}
        if path is not None:
            item["path"] = path
        if line is not None:
            item["line"] = line
        target.append(item)

    def error(self, code: str, message: str, path: str | None = None,
              line: int | None = None) -> None:
        self._add(self.errors, code, message, path, line)

    def warning(self, code: str, message: str, path: str | None = None,
                line: int | None = None) -> None:
        self._add(self.warnings, code, message, path, line)


def _valid_id(value: Any) -> bool:
    if not isinstance(value, str) or value != value.lower():
        return False
    if not _ID_RE.fullmatch(value) or value in {".", ".."} or ".." in value:
        return False
    return True


def _nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _unknown_keys(value: dict[str, Any], allowed: frozenset[str]) -> set[str]:
    return set(value).difference(allowed)


def _is_schema_v1(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == SCHEMA_VERSION


def _finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _nonnegative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _finite_positive_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        converted = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(converted) and converted > 0


def _finite_nonnegative_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        converted = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(converted) and converted >= 0


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _as_string_list(value: Any, allowed: frozenset[str] | None = None) -> list[str] | None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        return None
    if len(set(value)) != len(value):
        return None
    if allowed is not None and any(item not in allowed for item in value):
        return None
    return value


def _read_artifact(root: Path, relative: str, collector: _Collector,
                   *, missing_code: str, required: bool = True,
                   json_file: bool = False) -> Path | None:
    try:
        path = safe_file(root, relative)
    except FileNotFoundError:
        if required:
            collector.error(missing_code, "Required dataset artifact is missing", relative)
        return None
    except ValueError:
        collector.error("PATH_UNSAFE", "Dataset artifact path is unsafe", relative)
        return None
    except OSError:
        collector.error("PATH_UNSAFE", "Dataset artifact cannot be accessed", relative)
        return None
    try:
        size = path.stat().st_size
    except OSError:
        collector.error("PATH_UNSAFE", "Dataset artifact cannot be stat'ed", relative)
        return None
    maximum = MAX_JSON_BYTES if json_file else MAX_JSONL_BYTES
    if size > maximum:
        collector.error("INPUT_TOO_LARGE", f"Artifact exceeds the {maximum}-byte validation limit", relative)
        return None
    return path


def _read_json_object(root: Path, relative: str, collector: _Collector,
                      *, missing_code: str) -> dict[str, Any] | None:
    path = _read_artifact(root, relative, collector, missing_code=missing_code, json_file=True)
    if path is None:
        return None
    try:
        return strict_json_object(path)
    except (UnicodeDecodeError, json.JSONDecodeError, _DuplicateKeyError,
            _NonFiniteJSONError, RecursionError, ValueError, OSError):
        collector.error("JSON_INVALID", "Expected a bounded strict JSON object", relative)
        return None


def _iter_jsonl(root: Path, relative: str, collector: _Collector,
                *, missing_code: str, required: bool,
                max_records: int | None = None) -> Iterator[tuple[int, dict[str, Any]]]:
    if max_records is None:
        max_records = MAX_JSONL_RECORDS
    path = _read_artifact(root, relative, collector, missing_code=missing_code,
                          required=required, json_file=False)
    if path is None:
        return
    record_count = 0
    try:
        with path.open("rb") as stream:
            line_number = 0
            while True:
                raw = stream.readline(MAX_JSONL_LINE_BYTES + 1)
                if not raw:
                    break
                line_number += 1
                if len(raw) > MAX_JSONL_LINE_BYTES:
                    while raw and not raw.endswith(b"\n"):
                        raw = stream.readline(MAX_JSONL_LINE_BYTES + 1)
                    collector.error("JSONL_INVALID", "JSONL row exceeds the line-size limit", relative, line_number)
                    continue
                if not raw.strip():
                    collector.warning("JSONL_BLANK_LINE", "Blank JSONL line ignored", relative, line_number)
                    continue
                try:
                    text = raw.decode("utf-8", errors="strict")
                    value = _strict_loads(text)
                except (UnicodeDecodeError, json.JSONDecodeError, _DuplicateKeyError,
                        _NonFiniteJSONError, RecursionError, ValueError):
                    collector.error("JSONL_INVALID", "Expected one strict JSON object per line", relative, line_number)
                    continue
                if not isinstance(value, dict):
                    collector.error("JSONL_INVALID", "JSONL row must be an object", relative, line_number)
                    continue
                record_count += 1
                if record_count > max_records:
                    collector.error("INPUT_TOO_LARGE", "JSONL record count exceeds the validation limit", relative, line_number)
                    return
                yield line_number, value
    except (UnicodeDecodeError, OSError):
        collector.error("JSONL_INVALID", "JSONL file could not be read", relative)


def _add_hash(root: Path, relative: str, collector: _Collector,
              hashes: dict[str, str], cache: dict[Path, str], *, check_hashes: bool,
              expected: str | None = None, mismatch_code: str = "ASSET_HASH_MISMATCH",
              source_path: str | None = None) -> str | None:
    try:
        resolved = safe_file(root, relative)
    except FileNotFoundError:
        collector.error("ASSET_MISSING", "Referenced file is missing", source_path or relative)
        return None
    except ValueError:
        collector.error("PATH_UNSAFE", "Referenced file path is unsafe", source_path or relative)
        return None
    except OSError:
        collector.error("PATH_UNSAFE", "Referenced file cannot be accessed", source_path or relative)
        return None
    if not check_hashes:
        return None
    try:
        digest = cache.get(resolved)
        if digest is None:
            digest = file_sha256(resolved)
            cache[resolved] = digest
        hashes[relative] = digest
    except _FileChangedError:
        collector.error("FILE_CHANGED_DURING_HASH", "Referenced file changed while its hash was being computed", source_path or relative)
        return None
    except OSError:
        collector.error("ASSET_MISSING", "Referenced file could not be hashed", source_path or relative)
        return None
    if expected is not None and digest != expected:
        collector.error(mismatch_code, "File SHA-256 does not match its manifest value", source_path or relative)
    return digest


def _validate_taxonomy(taxonomy: dict[str, Any] | None, meta: dict[str, Any] | None,
                       collector: _Collector) -> str | None:
    if taxonomy is None:
        return None
    if not _is_schema_v1(taxonomy.get("schema_version")):
        collector.error("TAXONOMY_INVALID", "Taxonomy schema_version must be 1", "taxonomy.json")
    if _unknown_keys(taxonomy, _TAXONOMY_KEYS):
        collector.error("TAXONOMY_INVALID", "Taxonomy contains fields outside the P1 schema", "taxonomy.json")
    version = taxonomy.get("version")
    if not _valid_id(version):
        collector.error("TAXONOMY_INVALID", "Taxonomy version must be a canonical lowercase ID", "taxonomy.json")
    if meta is not None and version != meta.get("taxonomy_version"):
        collector.error("TAXONOMY_INVALID", "Taxonomy version does not match dataset metadata", "taxonomy.json")
    if taxonomy.get("status") != "draft":
        collector.error("TAXONOMY_INVALID", "Only the declared draft taxonomy status is supported", "taxonomy.json")
    source_refs = taxonomy.get("source_refs", [])
    if not isinstance(source_refs, list) or any(not isinstance(item, dict) for item in source_refs):
        collector.error("TAXONOMY_INVALID", "Taxonomy source_refs must be an array of objects", "taxonomy.json")
    classes = taxonomy.get("classes")
    if not isinstance(classes, list) or any(not isinstance(item, dict) for item in classes):
        collector.error("TAXONOMY_INVALID", "Taxonomy classes must be an array of objects", "taxonomy.json")
    else:
        codes: list[str] = []
        for item in classes:
            code = item.get("code")
            examples = item.get("examples")
            if (not isinstance(code, str) or not _nonempty_string(item.get("name"))
                    or not _nonempty_string(item.get("description"))
                    or not isinstance(examples, list)
                    or any(not _nonempty_string(example) for example in examples)):
                collector.error("TAXONOMY_INVALID", "Each class needs code, name, description and examples", "taxonomy.json")
                continue
            codes.append(code)
        if len(codes) != len(set(codes)) or set(codes) != STUDY_CLASSES:
            collector.error("TAXONOMY_INVALID", "Taxonomy must define LV, MV, HV and MC exactly once", "taxonomy.json")
    generic_labels = _as_string_list(taxonomy.get("generic_labels"))
    if generic_labels is None or set(generic_labels) != GENERIC_LABELS:
        collector.error("TAXONOMY_INVALID", "Taxonomy must preserve the six generic detector labels", "taxonomy.json")
    human_statuses = _as_string_list(taxonomy.get("human_label_statuses"))
    if human_statuses is None or set(human_statuses) != HUMAN_LABEL_STATUSES:
        collector.error("TAXONOMY_INVALID", "Taxonomy human_label_statuses do not match the P1 contract", "taxonomy.json")
    reasons = taxonomy.get("ambiguity_reasons")
    if (not isinstance(reasons, list) or not reasons
            or any(not _nonempty_string(reason) for reason in reasons)
            or len(reasons) != len(set(reasons))):
        collector.error("TAXONOMY_INVALID", "Taxonomy ambiguity_reasons must be unique non-empty strings", "taxonomy.json")
    return version if isinstance(version, str) else None


def _validate_metadata(meta: dict[str, Any] | None, collector: _Collector) -> tuple[str | None, str | None, str | None]:
    if meta is None:
        return None, None, None
    if not _is_schema_v1(meta.get("schema_version")):
        collector.error("DATASET_METADATA_INVALID", "dataset_manifest schema_version must be 1", "dataset_manifest.json")
    if _unknown_keys(meta, _META_KEYS):
        collector.error("DATASET_METADATA_INVALID", "dataset_manifest contains fields outside the P1 schema", "dataset_manifest.json")
    dataset_version = meta.get("dataset_version")
    taxonomy_version = meta.get("taxonomy_version")
    intended_use = meta.get("intended_use")
    if not _valid_id(dataset_version):
        collector.error("DATASET_METADATA_INVALID", "dataset_version must be a canonical lowercase ID", "dataset_manifest.json")
        dataset_version = None
    if not _valid_id(taxonomy_version):
        collector.error("DATASET_METADATA_INVALID", "taxonomy_version must be a canonical lowercase ID", "dataset_manifest.json")
        taxonomy_version = None
    if not isinstance(intended_use, str) or intended_use not in INTENDED_USES:
        collector.error("DATASET_METADATA_INVALID", "intended_use must be research or commercial", "dataset_manifest.json")
        intended_use = None
    state = meta.get("state")
    if not isinstance(state, str) or state not in {"draft", "frozen"}:
        collector.error("DATASET_METADATA_INVALID", "dataset state must be draft or frozen", "dataset_manifest.json")
    if not isinstance(meta.get("taxonomy_sha256"), str) or not _SHA256_RE.fullmatch(meta.get("taxonomy_sha256", "")):
        collector.error("DATASET_METADATA_INVALID", "taxonomy_sha256 must be lowercase SHA-256", "dataset_manifest.json")
    if _parse_datetime(meta.get("created_at")) is None:
        collector.error("DATASET_METADATA_INVALID", "created_at must be an ISO timestamp with timezone", "dataset_manifest.json")
    if "description" in meta and not isinstance(meta["description"], str):
        collector.error("DATASET_METADATA_INVALID", "description must be a string when present", "dataset_manifest.json")
    return dataset_version, taxonomy_version, intended_use


def _validate_permission_rows(root: Path, collector: _Collector, hashes: dict[str, str],
                              hash_cache: dict[Path, str], *, today: date,
                              check_hashes: bool, required: bool) -> dict[str, dict[str, Any]]:
    permissions: dict[str, dict[str, Any]] = {}
    records = _iter_jsonl(root, "permissions.jsonl", collector,
                          missing_code="PERMISSIONS_MISSING", required=required)
    for line, row in records:
        if _unknown_keys(row, _PERMISSION_KEYS):
            collector.error("PERMISSION_INVALID", "Permission row contains fields outside the P1 schema", "permissions.jsonl", line)
        permission_id = row.get("source_permission_id")
        if not _valid_id(permission_id):
            collector.error("PERMISSION_INVALID", "source_permission_id must be a canonical lowercase ID", "permissions.jsonl", line)
            continue
        if permission_id in permissions:
            collector.error("PERMISSION_INVALID", "source_permission_id is duplicated", "permissions.jsonl", line)
            continue

        status = row.get("status")
        purposes = _as_string_list(row.get("permitted_purposes"), PERMITTED_PURPOSES)
        intended = _as_string_list(row.get("intended_uses"), INTENDED_USES)
        if (not isinstance(status, str) or status not in {"approved", "pending", "rejected"}
                or purposes is None or intended is None):
            collector.error("PERMISSION_INVALID", "Permission status or purpose lists are invalid", "permissions.jsonl", line)
            continue
        permissions[permission_id] = row
        if status != "approved":
            if any(row.get(key) is not None for key in ("approved_by", "approved_at", "evidence_relative_path", "evidence_sha256")):
                collector.warning("PERMISSION_METADATA_IGNORED", "Approval/evidence metadata on a non-approved permission grants no rights", "permissions.jsonl", line)
            continue

        approved_by = row.get("approved_by")
        approved_at = _parse_datetime(row.get("approved_at"))
        evidence_path = row.get("evidence_relative_path")
        evidence_sha = row.get("evidence_sha256")
        if (not _nonempty_string(approved_by) or approved_at is None
                or not isinstance(evidence_path, str) or not isinstance(evidence_sha, str)
                or not _SHA256_RE.fullmatch(evidence_sha)):
            collector.error("PERMISSION_INVALID", "Approved permission needs approver, timezone-aware approval time and evidence SHA", "permissions.jsonl", line)
        else:
            _add_hash(root, evidence_path, collector, hashes, hash_cache,
                      check_hashes=check_hashes, expected=evidence_sha,
                      mismatch_code="EVIDENCE_HASH_MISMATCH", source_path="permissions.jsonl")
        if not PERMITTED_PURPOSES.issubset(set(purposes)):
            collector.error("PERMISSION_PURPOSE_MISSING", "Complete dataset permission must grant annotation, training, validation and evaluation", "permissions.jsonl", line)
        retention = _parse_date(row.get("retention_review_at"))
        expiry_value = row.get("expires_at")
        expiry = None if expiry_value is None else _parse_date(expiry_value)
        if retention is None:
            collector.error("PERMISSION_INVALID", "retention_review_at must be an ISO date", "permissions.jsonl", line)
        elif retention < today:
            collector.error("PERMISSION_RETENTION_EXPIRED", "Permission retention review date has passed", "permissions.jsonl", line)
        if expiry_value is not None and expiry is None:
            collector.error("PERMISSION_INVALID", "expires_at must be null or an ISO date", "permissions.jsonl", line)
        elif expiry is not None and expiry < today:
            collector.error("PERMISSION_EXPIRED", "Permission expiry date has passed", "permissions.jsonl", line)
    return permissions


def _validate_assets(root: Path, collector: _Collector, meta_dataset_version: str | None,
                     permissions: dict[str, dict[str, Any]], *, today: date,
                     check_rights: bool, check_hashes: bool,
                     hashes: dict[str, str], hash_cache: dict[Path, str]
                     ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, set[str]]]:
    assets: dict[str, dict[str, Any]] = {}
    clips: dict[str, dict[str, Any]] = {}
    content_splits: dict[str, set[str]] = {}
    path_seen: dict[str, int] = {}
    declared_hashes: dict[str, int] = {}
    rows = _iter_jsonl(root, "manifest.jsonl", collector,
                       missing_code="MANIFEST_MISSING", required=True)
    asset_count = 0
    for line, row in rows:
        asset_count += 1
        version = row.get("dataset_version")
        asset_id = row.get("media_asset_id")
        relative = row.get("relative_path")
        digest = row.get("sha256")
        permission_id = row.get("source_permission_id")
        purposes = _as_string_list(row.get("permitted_purposes"), PERMITTED_PURPOSES)
        source_kind = row.get("source_kind")
        site_id, camera_id = row.get("site_id"), row.get("camera_id")
        session_id, clip_id = row.get("capture_session_id"), row.get("clip_id")
        valid = True
        if not _is_schema_v1(row.get("schema_version")) or version != meta_dataset_version:
            valid = False
        if not _valid_id(asset_id) or not _valid_id(site_id) or not _valid_id(camera_id):
            valid = False
        if not _valid_id(session_id) or not _valid_id(clip_id) or not _valid_id(permission_id):
            valid = False
        if not isinstance(relative, str) or not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            valid = False
        if (purposes is None or not isinstance(source_kind, str)
                or source_kind not in {"project_recorded", "licensed_file", "other_cleared_source"}):
            valid = False
        if _unknown_keys(row, _MANIFEST_KEYS):
            valid = False
        if (not _positive_int(row.get("width")) or row.get("width") > 16384
                or not _positive_int(row.get("height")) or row.get("height") > 16384):
            valid = False
        if not _finite_positive_number(row.get("fps")) or float(row.get("fps")) > 1000:
            valid = False
        captured = row.get("captured_at_utc")
        if captured is not None and _parse_datetime(captured) is None:
            valid = False
        retention_value = row.get("retention_review_at")
        retention = None if retention_value is None else _parse_date(retention_value)
        if retention_value is not None and retention is None:
            valid = False
        if not valid:
            collector.error("MANIFEST_INVALID", "Manifest asset has invalid IDs, schema, path, purposes, timestamp or media metadata", "manifest.jsonl", line)
            continue

        if asset_id in assets:
            collector.error("ASSET_DUPLICATE_ID", "media_asset_id is duplicated", "manifest.jsonl", line)
            continue
        path_key = relative.casefold()
        if path_key in path_seen:
            collector.error("ASSET_PATH_DUPLICATE", "Media path is duplicated or collides by case", "manifest.jsonl", line)
        path_seen[path_key] = line
        if clip_id in clips:
            collector.error("ASSET_DUPLICATE_ID", "clip_id is duplicated", "manifest.jsonl", line)
            continue

        asset = dict(row)
        assets[asset_id] = asset
        clips[clip_id] = asset
        if retention is not None and retention < today:
            collector.error("PERMISSION_RETENTION_EXPIRED", "Asset retention review date has passed", "manifest.jsonl", line)

        actual_digest = _add_hash(root, relative, collector, hashes, hash_cache,
                                  check_hashes=check_hashes, expected=digest,
                                  mismatch_code="ASSET_HASH_MISMATCH", source_path="manifest.jsonl")
        compare_digest = actual_digest or digest
        declared_hashes.setdefault(compare_digest, line)

        if check_rights:
            permission = permissions.get(permission_id)
            if permission is None:
                collector.error("PERMISSION_INVALID", "Asset references an unknown source permission", "manifest.jsonl", line)
            elif permission.get("status") != "approved":
                collector.error("PERMISSION_NOT_APPROVED", "Asset permission is not approved", "manifest.jsonl", line)
            else:
                granted = set(permission.get("permitted_purposes", []))
                intended_uses = set(permission.get("intended_uses", []))
                if not set(purposes).issubset(granted):
                    collector.error("PERMISSION_PURPOSE_MISSING", "Manifest purposes exceed the approved permission", "manifest.jsonl", line)
                global_use = None
                # Dataset-level intended use is checked by the caller after metadata parsing.
                asset["_permission_intended_uses"] = intended_uses
                asset["_permission_granted_purposes"] = granted
                if retention is not None and retention < today:
                    collector.error("PERMISSION_RETENTION_EXPIRED", "Asset's retention review date has passed", "manifest.jsonl", line)
                if not purposes:
                    collector.error("PERMISSION_PURPOSE_MISSING", "Manifest asset must declare at least one permitted purpose", "manifest.jsonl", line)

    return assets, clips, content_splits


def _validate_splits(root: Path, collector: _Collector, assets: dict[str, dict[str, Any]],
                     clips: dict[str, dict[str, Any]], *, dataset_version: str | None,
                     taxonomy_version: str | None, group_by: str,
                     check_hashes: bool, hash_cache: dict[Path, str],
                     hashes: dict[str, str]) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]], dict[str, int]]:
    splits_by_group: dict[str, set[str]] = {}
    track_to_group: dict[tuple[str, str], tuple[str, str]] = {}
    clip_to_split: dict[str, str] = {}
    session_to_split: dict[tuple[str, str, str], str] = {}
    site_to_split: dict[str, str] = {}
    split_group_counts = {split: 0 for split in SPLITS}
    rows = _iter_jsonl(root, "split_manifest.jsonl", collector,
                       missing_code="SPLIT_MISSING", required=True)
    for line, row in rows:
        group_id = row.get("physical_vehicle_group_id")
        site_id = row.get("site_id")
        session_id = row.get("capture_session_id")
        clip_id = row.get("clip_id")
        task_id = row.get("cvat_task_id")
        track_ids = row.get("cvat_track_ids")
        split = row.get("split")
        basis = row.get("grouping_basis")
        if (_unknown_keys(row, _SPLIT_KEYS)
                or row.get("dataset_version") != dataset_version
                or row.get("taxonomy_version") != taxonomy_version
                or not all(_valid_id(item) for item in (group_id, site_id, session_id, clip_id, task_id))
                or not isinstance(split, str) or split not in SPLITS
                or not isinstance(basis, str) or basis not in GROUPING_BASES
                or not isinstance(track_ids, list)
                or any(not _valid_id(track_id) for track_id in track_ids)
                or len(track_ids) != len(set(track_ids))):
            collector.error("SPLIT_INVALID", "Split assignment has invalid schema, IDs, class, or track list", "split_manifest.jsonl", line)
            continue
        asset = clips.get(clip_id)
        if asset is None:
            collector.error("SPLIT_ORPHAN_REFERENCE", "Split assignment references an unknown clip_id", "split_manifest.jsonl", line)
            continue
        if (asset.get("site_id") != site_id
                or asset.get("capture_session_id") != session_id):
            collector.error("SPLIT_ORPHAN_REFERENCE", "Split assignment site/session does not match its media clip", "split_manifest.jsonl", line)
            continue
        group_splits = splits_by_group.setdefault(group_id, set())
        group_splits.add(split)
        if len(group_splits) > 1:
            collector.error("SPLIT_LEAKAGE", "A physical vehicle group crosses dataset splits", "split_manifest.jsonl", line)
        previous_clip_split = clip_to_split.get(clip_id)
        if previous_clip_split is not None and previous_clip_split != split:
            collector.error("SPLIT_LEAKAGE", "A source clip crosses dataset splits", "split_manifest.jsonl", line)
        clip_to_split[clip_id] = split
        session_key = (site_id, asset.get("camera_id", ""), session_id)
        previous_session_split = session_to_split.get(session_key)
        if previous_session_split is not None and previous_session_split != split:
            collector.error("SPLIT_LEAKAGE", "A camera capture session crosses dataset splits", "split_manifest.jsonl", line)
        session_to_split[session_key] = split
        if group_by == "site":
            previous_site_split = site_to_split.get(site_id)
            if previous_site_split is not None and previous_site_split != split:
                collector.error("SPLIT_LEAKAGE", "A site crosses dataset splits under group_by='site'", "split_manifest.jsonl", line)
            site_to_split[site_id] = split
        for track_id in track_ids:
            key = (task_id, track_id)
            previous = track_to_group.get(key)
            if previous is not None and previous != (group_id, split):
                collector.error("SPLIT_LEAKAGE", "A CVAT track ID is assigned to multiple groups or splits", "split_manifest.jsonl", line)
            track_to_group[key] = (group_id, split)
    for group_id, assignments in splits_by_group.items():
        if len(assignments) == 1:
            split_group_counts[next(iter(assignments))] += 1
    for clip_id in clips:
        if clip_id not in clip_to_split:
            collector.error("SPLIT_MISSING", "Manifest clip has no vehicle-group split assignment", "split_manifest.jsonl")
    return {
        "by_group": {group: next(iter(values)) for group, values in splits_by_group.items() if len(values) == 1},
        "by_clip": clip_to_split,
        "track_to_group": track_to_group,
    }, splits_by_group, split_group_counts


def _has_image_blob_fields(row: dict[str, Any]) -> bool:
    forbidden = {"image_jpeg_base64", "jpeg_base64", "image_base64", "image_bytes",
                 "frame_bytes", "crop_bytes", "encoded_image", "image_data", "blob"}
    for key, value in row.items():
        name = str(key).lower()
        if name in forbidden or ("base64" in name and isinstance(value, str)):
            return True
        if name in {"image", "jpeg", "frame", "crop"} and isinstance(value, (bytes, bytearray)):
            return True
    return False


def _validate_review_artifacts(root: Path, collector: _Collector, *, required: bool,
                               dataset_version: str | None, taxonomy_version: str | None,
                               assets: dict[str, dict[str, Any]], clips: dict[str, dict[str, Any]],
                               split_info: dict[str, Any], split_group_counts: dict[str, int],
                               check_hashes: bool, hashes: dict[str, str],
                               hash_cache: dict[Path, str]) -> tuple[int, int, dict[str, dict[str, set[str]]]]:
    crop_path = "exports/track_crops.jsonl"
    adjudication_path = "annotations/adjudication.jsonl"
    crops_exists = (root / crop_path).exists()
    adjudication_exists = (root / adjudication_path).exists()
    if required and not crops_exists:
        collector.error("REVIEW_DATA_MISSING", "Reviewed crop metadata is required", crop_path)
    if required and not adjudication_exists:
        collector.error("REVIEW_DATA_MISSING", "Adjudication metadata is required", adjudication_path)

    adjudication_ids: set[str] = set()
    adjudication_count = 0
    for line, row in _iter_jsonl(root, adjudication_path, collector,
                                 missing_code="REVIEW_DATA_MISSING", required=required):
        adjudication_count += 1
        if row.get("dataset_version") != dataset_version:
            collector.error("REVIEW_DATA_INVALID", "Adjudication dataset_version does not match", adjudication_path, line)
        if row.get("taxonomy_version") != taxonomy_version:
            collector.error("REVIEW_DATA_INVALID", "Adjudication taxonomy_version does not match", adjudication_path, line)
        record_id = row.get("review_record_id")
        if not _valid_id(record_id) or record_id in adjudication_ids:
            collector.error("REVIEW_DATA_INVALID", "review_record_id is missing, invalid or duplicated", adjudication_path, line)
        else:
            adjudication_ids.add(record_id)

    crop_count = 0
    seen_crops: set[tuple[str, str, str, int]] = set()
    class_groups: dict[str, dict[str, set[str]]] = {split: {code: set() for code in STUDY_CLASSES} for split in SPLITS}
    for line, row in _iter_jsonl(root, crop_path, collector,
                                 missing_code="REVIEW_DATA_MISSING", required=required):
        crop_count += 1
        if _unknown_keys(row, _CROP_KEYS):
            collector.error("REVIEW_DATA_INVALID", "Crop row contains fields outside the P2 metadata contract", crop_path, line)
        if _has_image_blob_fields(row):
            collector.error("REVIEW_DATA_INVALID", "Crop index must not contain image or video blobs", crop_path, line)
        required_strings = ("dataset_version", "taxonomy_version", "media_asset_id", "media_sha256",
                            "source_permission_id", "site_id", "capture_session_id", "clip_id",
                            "physical_vehicle_group_id", "cvat_task_id", "cvat_track_id",
                            "observed_label", "human_label_status", "split", "review_record_id")
        if any(not _nonempty_string(row.get(key)) for key in required_strings):
            collector.error("REVIEW_DATA_INVALID", "Crop index row is missing a required provenance or label field", crop_path, line)
            continue
        asset = assets.get(row["media_asset_id"])
        clip_id = row["clip_id"]
        clip_asset = clips.get(clip_id)
        split = row.get("split")
        task_id, track_id = row.get("cvat_task_id"), row.get("cvat_track_id")
        if row["dataset_version"] != dataset_version or row["taxonomy_version"] != taxonomy_version:
            collector.error("REVIEW_DATA_INVALID", "Crop index version does not match dataset metadata", crop_path, line)
        if (asset is None or clip_asset is None or asset is not clip_asset
                or asset.get("clip_id") != clip_id):
            collector.error("SPLIT_ORPHAN_REFERENCE", "Crop row references an unknown or mismatched media asset/clip", crop_path, line)
            continue
        if (row["media_sha256"] != asset.get("sha256")
                or row["source_permission_id"] != asset.get("source_permission_id")
                or row["site_id"] != asset.get("site_id")
                or row["capture_session_id"] != asset.get("capture_session_id")):
            collector.error("REVIEW_DATA_INVALID", "Crop provenance does not match its source asset", crop_path, line)
        if (not isinstance(split, str) or split not in SPLITS
                or split_info.get("by_clip", {}).get(clip_id) != split):
            collector.error("SPLIT_ORPHAN_REFERENCE", "Crop split does not match the source clip assignment", crop_path, line)
        group_id = row["physical_vehicle_group_id"]
        group_split = split_info.get("by_group", {}).get(group_id)
        if group_split != split:
            collector.error("SPLIT_ORPHAN_REFERENCE", "Crop group is absent from or disagrees with split manifest", crop_path, line)
        track_map = split_info.get("track_to_group", {})
        mapped = track_map.get((task_id, track_id))
        if mapped is not None and mapped != (group_id, split):
            collector.error("SPLIT_LEAKAGE", "Crop track identity disagrees with split assignment", crop_path, line)
        elif required and mapped is None:
            collector.error("SPLIT_ORPHAN_REFERENCE", "Crop track is missing from split manifest cvat_track_ids", crop_path, line)

        if not isinstance(row["observed_label"], str) or row["observed_label"] not in GENERIC_LABELS:
            collector.error("REVIEW_DATA_INVALID", "observed_label must remain one of the six generic labels", crop_path, line)
        study_class = row.get("study_class")
        label_status = row.get("human_label_status")
        if study_class is not None and (not isinstance(study_class, str) or study_class not in STUDY_CLASSES):
            collector.error("REVIEW_DATA_INVALID", "study_class must be LV, MV, HV, MC or null", crop_path, line)
        if not isinstance(label_status, str) or label_status not in HUMAN_LABEL_STATUSES:
            collector.error("REVIEW_DATA_INVALID", "human_label_status is not a P1 human annotation state", crop_path, line)
        if isinstance(label_status, str) and label_status in {"unresolved", "not_applicable"} and study_class is not None:
            collector.error("REVIEW_DATA_INVALID", "Unresolved or not-applicable human labels must have null study_class", crop_path, line)
        if isinstance(label_status, str) and label_status in {"reviewed", "adjudicated"} and study_class is None:
            collector.error("REVIEW_DATA_INVALID", "Reviewed hard labels need a study_class; use unresolved or not_applicable for null", crop_path, line)
        ambiguity_reason = row.get("ambiguity_reason")
        if ambiguity_reason is not None and not _nonempty_string(ambiguity_reason):
            collector.error("REVIEW_DATA_INVALID", "ambiguity_reason must be null or a non-empty string", crop_path, line)

        frame_id = row.get("frame_id")
        timestamp_ms = row.get("timestamp_ms")
        bbox = row.get("bbox_xyxy_pixels")
        if not _nonnegative_int(frame_id) or not _finite_nonnegative_number(timestamp_ms):
            collector.error("REVIEW_DATA_INVALID", "frame_id and timestamp_ms must be non-negative finite values", crop_path, line)
        if (not isinstance(bbox, list) or len(bbox) != 4
                or any(not _finite_number(value) for value in bbox)):
            collector.error("REVIEW_DATA_INVALID", "bbox_xyxy_pixels must contain four finite coordinates", crop_path, line)
        else:
            x1, y1, x2, y2 = (float(value) for value in bbox)
            if not (0 <= x1 < x2 <= asset["width"] and 0 <= y1 < y2 <= asset["height"]):
                collector.error("REVIEW_DATA_INVALID", "Crop box must be ordered and inside the source image bounds", crop_path, line)
        key = (row["media_asset_id"], task_id, track_id, frame_id if _nonnegative_int(frame_id) else -1)
        if key in seen_crops:
            collector.error("REVIEW_DATA_INVALID", "Duplicate crop row for the same source track/frame", crop_path, line)
        seen_crops.add(key)

        review_id = row["review_record_id"]
        if required and review_id not in adjudication_ids:
            collector.error("REVIEW_DATA_INVALID", "Crop row references a missing review_record_id", crop_path, line)
        if required and isinstance(study_class, str) and study_class in STUDY_CLASSES:
            if not isinstance(label_status, str) or label_status not in {"reviewed", "adjudicated"}:
                collector.error("REVIEW_DATA_INVALID", "Hard study labels must be reviewed or adjudicated", crop_path, line)
            elif isinstance(split, str) and split in SPLITS and isinstance(group_id, str):
                class_groups[split][study_class].add(group_id)

    if required and assets:
        for split in sorted(SPLITS):
            for study_class in sorted(STUDY_CLASSES):
                if not class_groups[split][study_class]:
                    collector.error("REVIEW_DATA_INVALID", f"No reviewed {study_class} vehicle group in {split} split", crop_path)
    return crop_count, adjudication_count, class_groups


def validate_dataset(
    root: Path,
    *,
    allow_empty: bool = False,
    check_hashes: bool = True,
    check_rights: bool = True,
    require_reviewed: bool = False,
    group_by: str = "session",
    today: date | None = None,
) -> dict[str, Any]:
    """Validate a private dataset tree without modifying it.

    The report is JSON-safe and bounded. ``ready_for_training`` is true only
    when reviewed inputs, rights and hashes are checked and a valid immutable
    ``dataset_lock.json`` exists. A successful draft validation is never a
    training-readiness claim.
    """
    if not isinstance(group_by, str) or group_by not in {"session", "site"}:
        raise ValueError("group_by must be 'session' or 'site'")
    if not isinstance(allow_empty, bool) or not isinstance(check_hashes, bool) or not isinstance(check_rights, bool) or not isinstance(require_reviewed, bool):
        raise TypeError("validation options must be booleans")
    if today is not None and not isinstance(today, date):
        raise TypeError("today must be datetime.date or None")
    current_day = today or datetime.now(timezone.utc).date()
    root = Path(root)
    collector = _Collector()
    hashes: dict[str, str] = {}
    hash_cache: dict[Path, str] = {}

    meta = _read_json_object(root, "dataset_manifest.json", collector,
                             missing_code="DATASET_METADATA_MISSING")
    dataset_version, taxonomy_version, intended_use = _validate_metadata(meta, collector)
    taxonomy = _read_json_object(root, "taxonomy.json", collector,
                                 missing_code="TAXONOMY_MISSING")
    _validate_taxonomy(taxonomy, meta, collector)

    if check_hashes:
        taxonomy_sha = (meta or {}).get("taxonomy_sha256")
        if taxonomy is not None:
            actual = _add_hash(root, "taxonomy.json", collector, hashes, hash_cache,
                               check_hashes=True, expected=taxonomy_sha,
                               mismatch_code="TAXONOMY_HASH_MISMATCH", source_path="taxonomy.json")
            if actual is None and taxonomy_sha:
                # The more specific mismatch is emitted only for a readable file.
                pass
    else:
        collector.warning("HASH_CHECK_SKIPPED", "Hash checks were disabled; this report cannot authorize training")

    if not check_rights:
        collector.warning("RIGHTS_CHECK_SKIPPED", "Rights checks were disabled; this report cannot authorize training")
    permissions = _validate_permission_rows(
        root, collector, hashes, hash_cache, today=current_day,
        check_hashes=check_hashes, required=check_rights,
    )
    if not check_hashes:
        # Permission evidence paths must still be safe and exist, even when
        # content hash comparisons are intentionally skipped.
        for permission in permissions.values():
            if permission.get("status") == "approved" and isinstance(permission.get("evidence_relative_path"), str):
                try:
                    safe_file(root, permission["evidence_relative_path"])
                except (OSError, ValueError):
                    collector.error("EVIDENCE_PATH_INVALID", "Approved permission evidence is missing or unsafe", "permissions.jsonl")

    assets, clips, _ = _validate_assets(
        root, collector, dataset_version, permissions, today=current_day,
        check_rights=check_rights, check_hashes=check_hashes,
        hashes=hashes, hash_cache=hash_cache,
    )

    if check_rights and intended_use is not None:
        for asset in assets.values():
            granted = asset.get("_permission_intended_uses", set())
            if intended_use not in granted:
                collector.error("PERMISSION_INTENDED_USE_DENIED", "Source permission does not allow the dataset intended_use", "manifest.jsonl")

    split_info, splits_by_group, split_group_counts = _validate_splits(
        root, collector, assets, clips, dataset_version=dataset_version,
        taxonomy_version=taxonomy_version, group_by=group_by,
        check_hashes=check_hashes, hash_cache=hash_cache, hashes=hashes,
    )
    declared_to_actual: dict[str, set[str]] = {}
    declared_occurrences: dict[str, int] = {}
    for asset in assets.values():
        digest = asset.get("sha256")
        if isinstance(digest, str):
            assigned = split_info.get("by_clip", {}).get(asset.get("clip_id"))
            declared_to_actual.setdefault(digest, set()).add(assigned or "unassigned")
            declared_occurrences[digest] = declared_occurrences.get(digest, 0) + 1
    duplicate_content_count = 0
    for digest, assigned_splits in declared_to_actual.items():
        occurrences = declared_occurrences[digest]
        if occurrences <= 1:
            continue
        duplicate_content_count += occurrences - 1
        if len(assigned_splits) > 1:
            collector.error("ASSET_CONTENT_DUPLICATE", "Identical media content occurs in multiple splits or has incomplete split assignment", "manifest.jsonl")
        else:
            collector.warning("ASSET_CONTENT_DUPLICATE", "Identical media content is listed more than once in the same split", "manifest.jsonl")

    if check_hashes:
        for relative in ("dataset_manifest.json", "manifest.jsonl", "split_manifest.jsonl", "permissions.jsonl"):
            try:
                safe_file(root, relative)
            except (FileNotFoundError, OSError, ValueError):
                continue
            _add_hash(root, relative, collector, hashes, hash_cache,
                      check_hashes=True, source_path=relative)
    else:
        for relative in ("manifest.jsonl", "split_manifest.jsonl", "permissions.jsonl"):
            if relative == "permissions.jsonl" and not check_rights:
                continue
            try:
                safe_file(root, relative)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                collector.error("PATH_UNSAFE", "Dataset artifact path is unsafe", relative)

    crop_count, adjudication_count, class_groups = _validate_review_artifacts(
        root, collector, required=require_reviewed,
        dataset_version=dataset_version, taxonomy_version=taxonomy_version,
        assets=assets, clips=clips, split_info=split_info,
        split_group_counts=split_group_counts, check_hashes=check_hashes,
        hashes=hashes, hash_cache=hash_cache,
    )
    for relative in ("exports/track_crops.jsonl", "annotations/adjudication.jsonl"):
        if relative not in hashes and check_hashes:
            try:
                safe_file(root, relative)
            except (FileNotFoundError, OSError, ValueError):
                continue
            _add_hash(root, relative, collector, hashes, hash_cache, check_hashes=True)

    if not assets:
        if allow_empty:
            collector.warning("DATASET_EMPTY", "Dataset is empty; it cannot be training-ready", "manifest.jsonl")
        else:
            collector.error("DATASET_EMPTY", "Dataset has no media assets", "manifest.jsonl")

    # The marker is authoritative and read-only. Import lazily to avoid coupling
    # this reusable validator to root lifecycle/CLI code.
    lock_exists = False
    lock_valid = False
    lock_path = root / "dataset_lock.json"
    try:
        safe_file(root, "dataset_lock.json")
        lock_exists = True
    except FileNotFoundError:
        lock_exists = False
    except ValueError:
        collector.error("LOCK_INVALID", "Dataset lock path is unsafe", "dataset_lock.json")
        lock_exists = True
    except OSError:
        collector.error("LOCK_INVALID", "Dataset lock path cannot be accessed", "dataset_lock.json")
        lock_exists = True
    if lock_exists:
        try:
            from .lifecycle import inspect_lock  # type: ignore[import-not-found]
            lock_report = inspect_lock(root)
            if isinstance(lock_report, dict):
                lock_valid = lock_report.get("exists") is True and lock_report.get("valid") is True
                for lock_hash_path, lock_hash in (lock_report.get("hashes") or {}).items():
                    if isinstance(lock_hash_path, str) and isinstance(lock_hash, str):
                        hashes.setdefault(lock_hash_path, lock_hash)
                if not lock_valid:
                    collector.error("LOCK_INVALID", "Frozen dataset lock is invalid", "dataset_lock.json")
            else:
                collector.error("LOCK_INVALID", "Frozen dataset lock inspector returned an invalid result", "dataset_lock.json")
        except Exception:
            collector.error("LOCK_INVALID", "Frozen dataset lock could not be validated", "dataset_lock.json")

    if meta is not None and meta.get("state") == "frozen" and not lock_exists:
        collector.error("LOCK_INVALID", "Metadata claims frozen state but dataset_lock.json is missing", "dataset_manifest.json")

    if not check_rights or not check_hashes:
        collector.warning("TRAINING_READINESS_CHECKS_INCOMPLETE", "Rights and hash checks must both be enabled for training readiness")
    valid = collector.error_count == 0
    checks_complete = bool(check_hashes and check_rights and require_reviewed and valid)
    ready_for_training = bool(checks_complete and lock_valid and assets)
    dataset_state = "frozen" if lock_valid and valid else "draft"

    counts: dict[str, Any] = {
        "assets": len(assets),
        "clips": len(clips),
        "groups": len(splits_by_group),
        "groups_by_split": split_group_counts,
        "sessions": len({(asset.get("site_id"), asset.get("camera_id"), asset.get("capture_session_id")) for asset in assets.values()}),
        "duplicate_content": duplicate_content_count,
        "crop_rows": crop_count,
        "adjudication_rows": adjudication_count,
        "reviewed_groups_by_split_class": {
            split: {code: len(groups) for code, groups in class_map.items()}
            for split, class_map in class_groups.items()
        },
    }
    return {
        "schema_version": 1,
        "dataset_version": dataset_version,
        "taxonomy_version": taxonomy_version,
        "valid": valid,
        "ready_for_training": ready_for_training,
        "readiness_scope": "artifact_integrity_and_review_metadata_only",
        "representativeness_validated": False,
        "checks_complete": checks_complete,
        "errors": collector.errors,
        "warnings": collector.warnings,
        "error_count": collector.error_count,
        "warning_count": collector.warning_count,
        "issues_truncated": collector.issues_truncated,
        "counts": counts,
        "hashes": dict(sorted(hashes.items())),
        "dataset_state": dataset_state,
    }
