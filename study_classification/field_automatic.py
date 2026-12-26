"""Automatic second pass for sealed single-recording field sessions.

The original trace remains the authority for frame IDs and timing. Workspaces
are per recording. Only validated results leave this module.
"""
from __future__ import annotations

from collections import Counter
from functools import cached_property
import json
from pathlib import Path
from time import perf_counter

from study_classification import field_passage_review as passage
from study_classification import field_three_wheeler as three
from study_classification import field_vertical
from study_classification.field_body import BodyScorer
from study_classification.field_continuity import repair
from study_classification.field_distant import zoom
from study_classification.field_gate_detection import detect
from study_classification.field_gate_recovery import approach_direction, review as gate_review
from study_classification.field_line_recovery import review as line_review
from study_classification.field_line_views import detect_roofs
from study_classification.field_recovery import recover
from study_classification.field_track_links import link_tracks
from study_classification.field_vehicle_views import collect, digest
from study_classification.field_wheel_body import classify, scoring_views
from study_classification.field_wheels import WheelScorer
from study_classification.uvh26_detector import create_detector
from vision.field_overhead import OverheadDetector, weights as overhead_weights

ROOT = Path(__file__).resolve().parents[1]
POLICY = "automatic_recording_v3"


class Models:
    """Load each verified local network at most once per recording batch."""

    def __init__(self, directory, device="cuda", checker=None, *, wheel_device=None):
        self.directory = Path(directory)
        self.device = device
        self.wheel_device = wheel_device or device
        self.checkpoint = checker or ROOT / "models/weights/candidates/yolov8s.pt"

    @cached_property
    def wheels(self):
        return WheelScorer(self.directory / "truckwheel/best.pt", device=self.wheel_device)

    @cached_property
    def body(self):
        return BodyScorer(self.directory / "body", device=self.device)

    @cached_property
    def aerial(self):
        return BodyScorer(self.directory / "body", device=self.device, aerial=True)

    @cached_property
    def uvh(self):
        return create_detector(ROOT, self.device)

    @cached_property
    def checker(self):
        return passage.load_checker(self.checkpoint)

    @cached_property
    def overhead(self):
        return OverheadDetector(ROOT, 2)


def classify_recording(models, result, video, trace, folder, *, baseline_only=False, three_wheelers=True):
    views = folder / "views"
    index = collect(video, result, views, archive=trace)
    names = scoring_views(result, index["views"])
    wheel_file, body_file = folder / "wheels.json", folder / "body.json"
    models.wheels.run(views, wheel_file, batch_size=24 if models.wheel_device == "cuda" else 12, names=names)
    models.body.run(views, body_file, names=names)
    first = report = classify(result, views, body_file, wheel_file)
    if not baseline_only:
        save(folder / "previous.json", first)
        targets = {t["track"] for t in first["tracks"] if t["trial"] == "UNKNOWN"}
        if targets:
            overhead = result["profile"].get("scene_profile", "").startswith("overhead")
            sub = folder / "recovery"
            crops = sub / "views"
            collect(video, result, crops, archive=trace, recovery_ids=targets)
            link_tracks(result, trace, views, crops, sub / "links.json")
            models.wheels.run(crops, sub / "wheels.json", recovery=True, overhead=overhead)
            models.body.run(crops, sub / "body.json")
            if overhead:
                zoom(video, crops, sub / "zoom.json")
                models.aerial.run(crops, sub / "aerial.json")
            report = recover(result, first, views, crops, sub / "body.json", sub / "wheels.json",
                             sub / "links.json", sub / "zoom.json", sub / "aerial.json")
    if three_wheelers:
        save(folder / "pre-3w.json", report)
        line = three.crossing_views(result, report, video, trace, models.body, folder / "line")
        evidence = three.verify_views(result, first, report, video, trace, models.uvh,
                                      folder / "three-wheelers.json", line_views=line)
        report = three.apply_three_wheelers(result, first, report, evidence, line_views=line)
    return report


def review_passages(models, result, previous, video, trace, views):
    meta = passage.collect(result, previous, video, trace, views)
    scorer = models.aerial if meta["overhead"] else models.body
    scorer.run(views, views / "body.json")
    passage.specialist(views, models.uvh)
    if meta["overhead"]:
        passage.roofs(views, models.overhead)
        passage.wide_roofs(result, video, trace, views, models.overhead)
    else:
        passage.local_check(views, models.checker, models.device)
    return passage.apply_review(result, previous, views, models.checkpoint.stem)


def save(path, payload):
    tmp = path.with_suffix(".tmp")
    with tmp.open("x", encoding="utf8") as stream:
        json.dump(payload, stream, separators=(",", ":"), allow_nan=False)
    tmp.replace(path)


def recover_line(models, result, previous, control, video, trace, mode, folder):
    if mode == "overhead":
        return control
    views = folder / "line.gz"
    wide = None
    if mode == "standard":
        direction = approach_direction(result, previous, control, trace)
        if direction is None:
            return control
        detect(result, video, views, models.uvh, stride=2, batch_size=16)
        reviewed = gate_review(result, previous, control, trace, views, approach=direction)
        reviewed.update(observations_sha256=digest(views), approach=direction)
        return reviewed
    if mode == "aerial":
        detect_roofs(result, video, views, ROOT)
    elif mode == "side":
        return line_review(
            result, previous, control, trace, views, mode,
            detect_side=lambda: detect(result, video, views, models.uvh, vertical=True),
        )
    elif mode in ("dense", "riders"):
        fast = mode == "riders"
        if not fast and overhead_weights(ROOT).is_file():
            direction = approach_direction(result, previous, control, trace, elevated=True)
            if direction is not None:
                meta = detect_roofs(result, video, views, ROOT)
                reviewed = line_review(result, previous, control, trace, views, mode, approach=direction)
                reviewed.update(observations_sha256=digest(views), approach=direction, detector=meta)
                return reviewed
        detect(result, video, views, models.uvh, stride=1 if fast else 3)
        if fast:
            wide = folder / "wide.gz"
            detect(result, video, wide, models.uvh, wide=True)
        control = gate_review(result, previous, control, trace, views, fast=fast, wide_file=wide)
        control.update(observations_sha256=digest(views), wide_sha256=digest(wide) if wide else None)
        if not fast:
            return control
    else:
        raise ValueError("Unknown recovery mode")
    return line_review(result, previous, control, trace, views, mode, wide_file=wide)


def run(models, video, folder, mode="standard", progress=print):
    """Consume the first stage once. Publish final.json only after all checks succeed."""
    start = perf_counter()
    primary = folder / "primary.json"
    trace = folder / "frames.gz"
    result = json.loads(primary.read_bytes())
    if result["session_frames"] != result["frames"] or not result.get("line"):
        raise ValueError("Automatic analysis requires one complete recording with a counting line")
    work = folder / "review"
    work.mkdir()
    timings = {}
    last = start

    def stage(name):
        nonlocal last
        now = perf_counter()
        timings[name] = now - last
        last = now
        progress(f"{name} finished in {timings[name]:.2f} s")

    progress("Checking wheels, body and three-wheelers")
    trial = classify_recording(models, result, video, trace, work)
    trial["input_sha256"] = digest(primary)
    stage("classification")
    previous = review_passages(models, result, trial, video, trace, work / "passages")
    save(work / "classes.json", previous)
    stage("passages")
    control = repair(result, previous, video, trace)
    save(work / "continuity.json", control)
    stage("continuity")
    final = recover_line(models, result, previous, control, video, trace, mode, work)
    final = field_vertical.review(models, result, previous, final, video, trace, mode)
    stage("line_recovery")
    if (digest(video) != final["source"] or final["source"] != result["source_info"]["sha256"]
            or final["session"] != result["session_id"] or digest(trace) != final["trace"]
            or digest(primary) != trial["input_sha256"] or final["frames"] != result["frames"]
            or Counter(e["trial"] for e in final["events"]) != Counter(final["counts"])):
        raise ValueError("Inconsistent automatic analysis result")
    final["automatic"] = dict(
        policy=POLICY, mode=mode, device=models.device, input_sha256=trial["input_sha256"],
        primary_seconds=result["seconds"], review_seconds=perf_counter() - start, stage_seconds=timings,
        passage_model=previous["passage_model"], passage_weights=previous["passage_weights"],
        line_detector=final.get("detector", {}).get("model"),
        line_direction=final.get("approach"), line_skip_reason=final.get("skip_reason"),
        vertical_review=final.get("vertical_review"),
        body_sha256=trial["body_sha256"], wheel_sha256=trial["wheel_sha256"],
        three_wheeler_sha256=trial["three_wheeler_sha256"],
    )
    save(folder / "final.json", final)
    return final
