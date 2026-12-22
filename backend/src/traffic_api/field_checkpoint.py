"""Versioned JSON recovery points for sealed segments. Shared by the owner and worker."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

VERSION = 1
# Leave space within the worker's 16 MiB message limit for the segment result.
MAX_BYTES = 12 * 1024 * 1024


def encode(document):
    raw = json.dumps(document, allow_nan=False, ensure_ascii=True, separators=(",", ":"))
    if len(raw) > MAX_BYTES:
        raise ValueError("Field checkpoint exceeds size limit")
    return raw


def _digest(segment, raw):
    identity = [segment[k] for k in ("id", "camera", "epoch", "seq", "sha", "shift_id")]
    return hashlib.sha256((json.dumps(identity) + "\n" + raw).encode("ascii")).hexdigest()


def _validate(document, result):
    """Bind the session and result cursor before a worker snapshot becomes durable."""
    if (
        not isinstance(document, dict)
        or document.get("version") != VERSION
        or document.get("camera") != result["camera_id"]
        or document.get("epoch") != result["epoch"]
        or document.get("seq") != result["sequence"]
        or document.get("session") != result["session_id"]
        or document.get("frame_id") != result["session_frames"]
        or document.get("counts") != result["counts"]
        or document.get("started_at") != result.get("session_started_at")
        or not isinstance(document.get("motion"), list)
        or str(UUID(document["session"])) != document["session"]
    ):
        raise ValueError("Field checkpoint does not describe the completed segment")


@dataclass(frozen=True)
class Checkpoint:
    """CAS the durable predecessor in the same transaction as its successor."""

    predecessor_id: int | None
    raw: str
    digest: str


def prepare(segment, result, predecessor, resumed):
    doc = result.pop("checkpoint", None)
    _validate(doc, result)
    raw = encode(doc)
    checkpoint = Checkpoint(predecessor["id"] if predecessor else None, raw, _digest(segment, raw))
    result["recovery"] = dict(
        version=VERSION, digest=checkpoint.digest, resumed=resumed, predecessor_id=checkpoint.predecessor_id
    )
    return checkpoint


def contiguous(predecessor, row):
    if (
        not predecessor
        or row.get("discontinuity")
        or row.get("source_pts_discontinuity")
        or predecessor["camera"] != row["camera"]
        or predecessor["epoch"] != row["epoch"]
        or predecessor["seq"] + 1 != row["seq"]
        or predecessor["shift_id"] != row["shift_id"]
        or predecessor["line"] != row["line"]
    ):
        return False
    previous, current = predecessor["started"], row["started"]
    if previous is None or current is None:
        return previous is current
    elapsed = datetime.fromisoformat(current) - datetime.fromisoformat(previous)
    return abs(elapsed.total_seconds() - predecessor["seconds"]) <= 0.002


def load(store, predecessor, prior):
    """Missing or damaged announced state must never silently reset a continuous track."""
    with store.db() as db:
        saved = db.execute(
            "SELECT position,segment_id,payload FROM field_checkpoints WHERE camera=?",
            (predecessor["camera"],),
        ).fetchone()
    if saved and saved["position"] > (predecessor.get("archive_id") or predecessor["id"]):
        # A retry of an earlier failed segment must never rewind a newer live session.
        return None
    if (
        not saved
        or saved["segment_id"] != predecessor["id"]
        or prior["recovery"].get("version") != VERSION
        or len(saved["payload"]) > MAX_BYTES
        or _digest(predecessor, saved["payload"]) != prior["recovery"].get("digest")
    ):
        raise RuntimeError("Missing or damaged field checkpoint. Verify the field catalog before retrying.")
    doc = json.loads(saved["payload"])
    _validate(doc, prior)
    return doc
