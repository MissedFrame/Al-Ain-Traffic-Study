"""Bound extra near-line evidence to review only. Automatic votes are never fed these detections."""

from __future__ import annotations

from dataclasses import dataclass
from math import hypot, prod, sqrt
from time import perf_counter

from backend.src.traffic_api.passage_engine import VEHICLE_LABELS
from study_classification.uvh26_matching import match_frame
from vision.field_inference import DeviceFailure
from vision.field_state import local_id

MAX_VIEWS = 8
MAX_DESCRIPTORS = 2048
MAX_RETAINED_BYTES = 64 * 1024 * 1024
CONFLICTS = frozenset(("conflicting_study_classes", "motorcycle_family_conflict", "car_to_heavy_vehicle"))


@dataclass(frozen=True, slots=True)
class _View:
    frame_id: int
    elapsed: int
    quality: float
    confidence: float
    boxes: dict
    pts: int
    time_base: str
    shape: tuple


class CrossingReview:
    """Keep one high-quality, unsampled view per target from a small line corridor."""

    def __init__(self, state):
        self.state = state
        self.offset = state.frame_id
        self.best = {}
        self.retained = {}
        lines = [state.line] if state.line else []
        if state.movement:
            lines.extend(line for _, line in state.movement.gates)
        self.corridors = []
        for line in lines:
            x, y = line["start"]
            x2, y2 = line["end"]
            self.corridors.append((x, y, x2 - x, y2 - y, hypot(x2 - x, y2 - y)))

    def _distance(self, cx, bottom):
        nearest = float("inf")
        for x, y, dx, dy, length in self.corridors:
            ax, ay = cx - x, bottom - y
            position = (ax * dx + ay * dy) / (length * length)
            if 0 <= position <= 1:
                nearest = min(nearest, abs(ax * dy - ay * dx) / length)
        return nearest

    def consider(self, captured, metadata, elapsed, boxes):
        if captured.bgr.nbytes > MAX_RETAINED_BYTES:
            return
        for obj in metadata["objects"]:
            if not (obj["observed"] and obj["confirmed"] and obj["label"] in VEHICLE_LABELS):
                continue
            key = local_id(obj["track_id"], self.state.session)
            if key not in boxes:
                continue
            left, top, right, bottom = boxes[key][1]
            distance = self._distance((left + right) / 2, bottom)
            if distance > 0.1:
                continue
            # Image extent and detector confidence rank review frames, never vote strength.
            confidence = float(obj.get("confidence", 0))
            quality = confidence * sqrt((right - left) * (bottom - top)) / (1 + distance * 10)
            if min(left, top, 1 - right, 1 - bottom) < 0.005:
                quality *= 0.5
            if key in self.best and self.best[key].quality >= quality:
                continue
            if key not in self.best and len(self.best) >= MAX_DESCRIPTORS:
                # Prefer existing unresolved crossing descriptors over resolved tracks.
                evict = next((k for k in self.best if k not in self.state.active), None)
                if evict is None:
                    continue
                del self.best[evict]
                self.retained.pop(evict, None)
            self.best[key] = _View(
                captured.frame_id,
                elapsed,
                quality,
                confidence,
                boxes,
                captured.source_time["pts"],
                captured.source_time["time_base"],
                captured.bgr.shape,
            )
            self.retained[key] = captured.bgr
            while (
                len(self.retained) > MAX_VIEWS
                or sum(image.nbytes for image in self.retained.values()) > MAX_RETAINED_BYTES
            ):
                del self.retained[min(self.retained, key=lambda k: (self.best[k].quality, -k))]

    def _decode_missing(self, media, av, missing, pixels, telemetry):
        # Make one pass only as far as the final evicted target. Never re-run
        # detection or tracking, and compare the first-pass presentation clock.
        start = perf_counter()
        media.seek(0)
        with av.open(
            media, mode="r", options={"protocol_whitelist": "file", "enable_drefs": "0"}, timeout=(5.0, 5.0)
        ) as container:
            video = container.streams.video[0]
            video.thread_type = "AUTO"
            for fid, native in enumerate(container.decode(video), start=self.offset + 1):
                view = missing.pop(fid, None)
                if view is None:
                    continue
                if native.pts != view.pts or str(native.time_base) != view.time_base:
                    raise ValueError("Review source timestamp changed")
                image = native.to_ndarray(format="bgr24")
                if image.shape != view.shape:
                    raise ValueError("Review source dimensions changed")
                pixels[fid] = image
                telemetry["review_redecoded"] += 1
                if not missing:
                    break
        telemetry["review_decode_ms"] += (perf_counter() - start) * 1000
        if missing:
            raise ValueError("Missing review source frame")

    def finish(self, result, engine, telemetry, media):
        candidates = {}
        targets = {}
        for tid, row in result.rows.items():
            if not (row["crossings"] or row.get("gate_events")) or row["study_class"] != "UNKNOWN":
                continue
            candidates[tid] = dict(
                track_id=tid,
                reason=row["reason"],
                study_class=row["study_class"],
                conflict=row["reason"] in CONFLICTS,
                supporting_views=row["supporting_views"],
                frames=[],
            )
        # Select the GPU budget *after* all ordinary votes have been applied.
        # The fast cache may contain exclusively resolved vehicles on long files.
        eligible = [k for k in candidates if k in self.best]
        telemetry["review_eligible"] = len(eligible)
        remaining = MAX_RETAINED_BYTES
        for tid in sorted(eligible, key=lambda k: (not candidates[k]["conflict"], -self.best[k].quality, k)):
            view = self.best[tid]
            if view.frame_id in targets:
                continue
            size = prod(view.shape)
            if len(targets) >= MAX_VIEWS or size > remaining:
                continue
            targets[view.frame_id] = view
            remaining -= size
        pixels = {
            self.best[k].frame_id: image
            for k, image in self.retained.items()
            if self.best[k].frame_id in targets
        }
        self.retained.clear()
        missing = {fid: view for fid, view in targets.items() if fid not in pixels}
        if missing:
            self._decode_missing(media, engine.av, missing, pixels, telemetry)
        ordered = [
            (self.state.session, fid, view.elapsed, view.boxes, pixels[fid])
            for fid, view in sorted(targets.items())
        ]
        for i in range(0, len(ordered), engine.batch_size):
            job = engine.pool.submit(engine.infer, ordered[i : i + engine.batch_size])
            for f, detections in engine.collect(job, telemetry):
                telemetry["review_samples"] += 1
                try:
                    matches = match_frame({key: box for key, (_, box) in f.objects.items()}, detections)
                except (ValueError, TypeError, KeyError, IndexError) as exc:
                    raise DeviceFailure("Malformed UVH review evidence") from exc
                for tid in eligible:
                    view = self.best[tid]
                    if view.frame_id != f.frame_id:
                        continue
                    match = matches.get(tid)
                    candidates[tid]["frames"].append(
                        dict(
                            frame_id=f.frame_id,
                            elapsed_us=view.elapsed,
                            box=list(view.boxes[tid][1]),
                            confidence=view.confidence,
                            quality=round(view.quality, 6),
                            matched_class=match.study_class if match else None,
                            native_label=match.raw_label if match else None,
                            match_confidence=match.confidence if match else None,
                        )
                    )
        self.best.clear()
        return sorted(candidates.values(), key=lambda r: (not r["conflict"], r["track_id"]))
