"""Read-only vehicle proposals for an offline Studio replay of one full clip.

Field and Studio track numbers are unrelated. The two runs must describe
the same media bytes and every presentation time. Associate only confirmed
observations, keeping ambiguous matches and field abstentions unresolved.
"""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from study_classification.itc import validate_detail
from study_classification.tmc_vehicle import TrackEvidence, apply_vehicle_evidence
from study_classification.recording_uvh26 import UVH26_MODEL
from vision.field_dense import DENSE_PRECISION_POLICY, dense_precision_digest
from vision.field_geometry import iter_geometry

from . import recording_measurements as rm
from .field_transport import signature
from .recording_measurements import _require as check

_LABELS = {"CAR": "car", "MC": "motorcycle", "BUS": "bus"}
_METHOD = "studio_field_overlap_v1"
# Preserve the precise original 10 Hz workers for paired before/after reviews.
_LEGACY_WORKER = (
    "uvh26_dense_precision_v1",
    "b384ddd7d795e1837950f207cd93cf09d50727b5811a848a2e79e3b66435677c",
    "ac1437697bbeaefe808aef30f78f242341a3df73289ce1453603729e6430099c",
)
_ROOT = Path(__file__).resolve().parents[3]


def _read(path, limit):
    signature = rm._file_identity(path)
    check(0 < signature[2] <= limit, "Oversized or empty field evidence.")
    with path.open("rb") as f:
        handle = rm._handle_signature(f, signature)
        data = f.read(limit + 1)
        check(
            len(data) == signature[2] and rm._handle_signature(f, signature) == handle,
            "Field evidence changed during inspection.",
        )
    check(rm._file_identity(path) == signature, "Field evidence changed during inspection.")
    return rm._read_json(data), sha256(data).hexdigest(), signature


def _iou(a, b):
    left, top, right, bottom = a
    x, y, u, v = b
    width = min(right, u) - max(left, x)
    height = min(bottom, v) - max(top, y)
    if width <= 0 or height <= 0:
        return 0
    intersection = width * height
    return intersection / ((right - left) * (bottom - top) + (u - x) * (v - y) - intersection)


def _pairs(studio, field):
    """Mutually unique same-frame overlaps, including all competing labels."""
    by_studio, by_field, matches = Counter(), Counter(), {}
    for tid, _, box in studio:
        for fid, *target in field:
            overlap = _iou(box, target)
            if overlap >= 0.4:
                by_studio[tid] += 1
                by_field[fid] += 1
            if overlap >= 0.6:
                matches[tid] = fid
    return {tid: fid for tid, fid in matches.items() if by_studio[tid] == by_field[fid] == 1}


class StudioEvidence:
    def __init__(self, directory, status):
        self.directory = Path(directory).absolute()
        rm._owned_directory(self.directory)
        manifest, receipt_sha, receipt = _read(self.directory / "complete.json", 65536)
        check(isinstance(manifest, list) and len(manifest) == 1, "Expected one complete field clip.")
        clip = manifest[0]
        check(
            clip["sha"] == status["input_sha256"] and clip["frames"] == status["accepted_frames"],
            "Field analysis does not match the retained input digest or length.",
        )
        result, result_sha, worker = _read(self.directory / "000.json", 32 * 1024**2)
        self.signatures = {"complete.json": receipt, "000.json": worker}
        if "result_sha256" in clip:
            check(clip["result_sha256"] == result_sha, "Field result digest mismatch.")
        current = (DENSE_PRECISION_POLICY, dense_precision_digest(10), signature(_ROOT))
        detector = rm._read_json((_ROOT / "models/model-manifest.json").read_bytes())["onnx_export"]
        accepted = {detector["sha256"], *(b["sha256"] for b in detector.get("additional_builds", []))}
        check(
            type(result["sequence"]) is int
            and result["sequence"] == 0
            and result["session_break"] == "start"
            and isinstance(clip["session"], str)
            and bool(clip["session"])
            and result["session_id"] == clip["session"]
            and type(result["uvh_samples"]) is int
            and result["uvh_samples"] >= 0
            and result["frames"] == result["session_frames"] == clip["frames"]
            and result["session_uvh_samples"] == result["uvh_samples"] == clip["samples"]
            and result["scene_profile"] == "dense_precision"
            and (result["policy_id"], result["policy_sha256"], result["software_sha256"])
            in (_LEGACY_WORKER, current)
            and result["model_sha256"] == UVH26_MODEL["checkpoint_sha256"]
            and result["detector_sha256"] in accepted,
            "Field identity, model, policy or session mismatch.",
        )
        self.source = dict(
            method=_METHOD,
            result_sha256=result_sha,
            manifest_sha256=receipt_sha,
            result_digest_in_manifest="result_sha256" in clip,
            **{
                k: result[k]
                for k in (
                    "session_id",
                    "policy_id",
                    "policy_sha256",
                    "model_sha256",
                    "detector_sha256",
                    "software_sha256",
                    "frames",
                    "uvh_samples",
                )
            },
        )
        self.tracks = {}
        flagged = {item["track_id"] for item in result["review_candidates"] if item["conflict"]}
        self.eligible = {}
        self.consensus = {}
        for row in result["tracks_detail"]:
            tid = row["track_id"]
            check(type(tid) is int and tid > 0 and tid not in self.tracks, "Invalid field track identity.")
            check(
                all(type(row[k]) is int for k in ("first_frame", "last_frame", "observed_frames"))
                and 1 <= row["first_frame"] <= row["last_frame"] <= result["frames"]
                and 1 <= row["observed_frames"] <= row["last_frame"] - row["first_frame"] + 1,
                "Invalid field track bounds.",
            )
            self.tracks[tid] = row
            detail = validate_detail(row, row["study_class"], row["supporting_views"])
            views = sum(json.loads(detail["native_votes"]).values())
            check(
                views <= row["observed_frames"] and views <= result["uvh_samples"],
                "Field votes exceed observed evidence.",
            )
            # Supplemental recovery keeps exactly three independent supporting
            # views. The retained native history can include additional agreeing
            # primary observations. Never count these as additional support.
            supported = (row["reason"] == "consistent_track_votes" and views == row["supporting_views"]) or (
                row["reason"] == "corroborated_field_views" and row["supporting_views"] == 3
            )
            if (
                tid not in flagged
                and row.get("label_consistent") is True
                and supported
                and detail["itc_reason"] == "independent_views"
                and _LABELS.get(detail["itc_auto"]) == row["label"]
            ):
                self.eligible[tid] = row
            elif (
                detail["itc_auto"] == "UNKNOWN"
                and row.get("label_consistent") is True
                and detail["itc_reason"] == "conflicting_native_classes"
            ):
                # An abstention is never a clean label. Keep the complete conflict
                # and reapply the desktop vote policy only after both traces agree.
                evidence = TrackEvidence()
                evidence.observe(row, review_conflict=tid in flagged)
                if evidence.native_votes and not evidence.veto:
                    self.consensus[tid] = evidence
        check(
            len(self.tracks) == result["tracks"]
            and Counter(r["study_class"] for r in self.tracks.values()) == Counter(result["counts"]),
            "Incomplete field track inventory.",
        )
        self.frames = iter_geometry(result["frame_geometry"])
        self.seen = Counter()
        self.history = defaultdict(list)

    def observe(self, frame, elapsed_us, boxes):
        """Check all PTS, including empty frames, against the verified Studio trace."""
        fid, us, field = next(self.frames, (None, None, None))
        check(fid == frame and abs(us - elapsed_us) <= 1, "Field frame or presentation time mismatch.")
        for tid, *box in field:
            row = self.tracks[tid]
            check(
                row["first_frame"] <= frame <= row["last_frame"]
                and (self.seen[tid] or frame == row["first_frame"])
                and (frame != row["last_frame"] or box == row["last_box"]),
                "Field geometry is inconsistent with track evidence.",
            )
            self.seen[tid] += 1
            check(
                (self.seen[tid] == row["observed_frames"]) == (frame == row["last_frame"]),
                "Field observation count mismatch.",
            )
        studio = [
            (tid, label, box)
            for tid, label, box, confirmed, observed in boxes
            if confirmed and observed and label in rm.passage_engine.VEHICLE_LABELS
        ]
        pairs = _pairs(studio, field)
        for tid, label, _ in studio:
            self.history[tid].append((frame, label, pairs.get(tid)))

    def classify(self, events):
        check(
            next(self.frames, None) is None
            and self.seen == {key: row["observed_frames"] for key, row in self.tracks.items()},
            "Incomplete field geometry.",
        )
        proposals, owners = [], defaultdict(set)
        visits = Counter(e["track_id"] for e in events)
        uses = Counter()
        for event in events:
            if event["kind"] != "movement":
                continue
            start, end = event["entry_before"], event["exit_frame"]
            route = [v for v in self.history[event["track_id"]] if start <= v[0] <= end]
            identities = {tid for _, _, tid in route if tid is not None}
            for tid in identities:
                owners[tid].add(event["track_id"])
            if len(identities) != 1:
                continue
            tid = identities.pop()
            uses[tid] += 1
            row = self.eligible.get(tid)
            if tid in self.consensus:
                row = self.tracks[tid]
            if row is None or any(label != row["label"] for _, label, _ in route):
                continue
            hits = [frame for frame, _, matched in route if matched == tid]
            if (
                len(hits) >= 3
                and len(hits) * 4 >= len(route) * 3
                and hits[0] <= event["entry_frame"] + 1
                and hits[-1] >= event["exit_before"] - 1
            ):
                proposals.append((event, tid, row, len(hits), len(route)))
        for event, tid, row, matched, observed in proposals:
            if len(owners[tid]) != 1:
                continue
            if tid in self.consensus:
                # A second track or a weak match at either gate vetoes the
                # transfer. No votes are pooled across trackers or identities.
                if (
                    visits[event["track_id"]] != 1
                    or uses[tid] != 1
                    or matched < 5
                    or 10 * matched < 9 * observed
                ):
                    continue
                probe = dict(
                    event,
                    vehicle_class="UNKNOWN",
                    class_conflict=True,
                    class_revision=0,
                    broad_class=row["study_class"],
                    decision="pending",
                )
                apply_vehicle_evidence(probe, self.consensus[tid])
                if not probe.get("class_proposal"):
                    continue
                event.update(
                    class_method="studio_uvh_consensus_v1",
                    field_vehicle_class="UNKNOWN",
                    class_proposal=probe["class_proposal"],
                    class_support=probe["class_support"],
                    class_views=probe["class_views"],
                    class_native_votes=probe["class_native_votes"],
                    class_field_track=tid,
                    class_matched_frames=matched,
                    class_observed_frames=observed,
                )
                continue
            event.update(
                class_method=_METHOD,
                class_proposal=row["itc_auto"],
                class_support=row["supporting_views"],
                class_views=sum(json.loads(row["native_votes"]).values()),
                class_native_votes=row["native_votes"],
                class_field_track=tid,
                class_matched_frames=matched,
                class_observed_frames=observed,
            )

    def recheck(self):
        rm._owned_directory(self.directory)
        check(
            all(rm._file_identity(self.directory / k) == sig for k, sig in self.signatures.items()),
            "Field evidence changed during replay.",
        )
