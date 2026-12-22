"""Bounded, passive endurance sampling. No source connection, recorder commands or model loading."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
import math
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
from urllib.parse import urlsplit

from dataset_tools.paths import _absolute_path_without_reparse

from . import field_media_archive as archive
from .field_api import status
from .field_preview import FRESH_SECONDS
from .field_store import FieldConfig, camera_identity, load_config

DAY = 86400
ROOT = Path(__file__).resolve().parents[3]
PROBE = ROOT / ".toolchain/ffmpeg/bin/ffprobe.exe"
TOOLS = {"mediamtx": ROOT / ".toolchain/mediamtx/mediamtx.exe",
         "ffmpeg": ROOT / ".toolchain/ffmpeg/bin/ffmpeg.exe", "ffprobe": PROBE}
ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error, subprocess.SubprocessError)


def _source(cfg):
    local = [urlsplit(url).hostname == "127.0.0.1" for c in cfg.cameras for url in (c.main, c.sub) if url]
    return "simulation" if all(local) else "mixed" if any(local) else "private_network"


def deployment_id(home, cfg):
    """Bind observations to this campaign and both streams, excluding RTSP userinfo."""
    settings = cfg.model_dump()
    for camera in settings["cameras"]:
        for key in ("main", "sub"):
            if camera[key]:
                url = urlsplit(camera[key])
                camera[key] = (url.scheme, url.hostname, url.port, url.path, url.query)
    return sha256(json.dumps([str(home), settings], sort_keys=True).encode()).hexdigest()


def _num(value, *, count=False):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (count and type(value) != int):
        raise ValueError("Invalid telemetry")
    return value


def _timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _capacity(cfg, seconds):
    # Keep the field service admission formula. A probe never reserves a volume.
    from .field_service import required_bytes
    return math.ceil(required_bytes(cfg, {c.camera_id: {"until": seconds} for c in cfg.cameras}, 0))


def preflight(home: Path, seconds=DAY):
    """Inspect configuration and drive budget without opening any RTSP connections."""
    if not 1 <= seconds <= 7 * DAY:
        raise ValueError("Invalid duration")
    cfg = load_config(home)
    volume = cfg.archive_root(home)
    while not volume.exists() and volume != volume.parent:
        volume = volume.parent
    if not volume.is_dir():
        raise ValueError("Unavailable recording volume")
    free = shutil.disk_usage(_absolute_path_without_reparse(volume)).free
    required = _capacity(cfg, seconds)
    missing = [k for k, path in TOOLS.items() if not path.is_file()]
    cameras = {
        c.camera_id: dict(secondary=bool(c.sub), counting_line=bool(c.line), calibrated=bool(c.calibration_id),
                          clock_observation=bool(c.sync_checked_at), peak_mbps=c.max_mbps)
        for c in cfg.cameras
    }
    issues = []
    if free < required:
        issues.append("insufficient_archive_budget")
    if cfg.shift_hours * 3600 < seconds:
        issues.append("short_shift_limit")
    if missing:
        issues.append("missing_media_tools")
    # An operator must verify physical sources even when all addresses are private.
    return dict(mode="preflight", source=_source(cfg), deployment_id=deployment_id(home, cfg),
                duration_seconds=seconds, cameras=cameras,
                peak_main_mbps=sum(c.max_mbps for c in cfg.cameras), archive_free_bytes=free,
                required_bytes=required, reserve_bytes=cfg.reserve_gib * 1024**3,
                shift_limit_seconds=cfg.shift_hours * 3600, missing_tools=missing,
                budget_passed=free >= required, issues=issues, preflight_passed=not issues,
                all_previews_configured=all(c.sub for c in cfg.cameras),
                cameras_contacted=False, qualified_24h_capture=False, qualified_24h_live=False)


class _Camera:
    """One bounded set of counters per camera. Never retain raw connection details."""
    def __init__(self, spec):
        self.preview = bool(spec.sub)
        self.issues = Counter()
        self.analysis_issues = Counter()
        self.epoch = self.shift = None
        self.first = self.last = None
        self.samples = self.preview_misses = self.epoch_changes = self.stalls = 0
        self.frame_start = self.frames = self.progress = 0
        self.pending = self.max_pending = self.max_backlog = self.max_delay = 0
        self.min_free = None
        self.health = Counter()

    def _health(self, row, now):
        """Keep propagation delays distinct from FFmpeg progress and archive gaps."""
        health = self.health
        for key in ("preview_restarts", "preview_write_errors", "catalog_pending_segments"):
            if key in row:
                health[key] = max(health[key], _num(row[key], count=True))
        if row.get("catalog_pending_segments") or row.get("catalog_delivery_failed"):
            health["catalog_pending_samples"] += 1
        if "sampled_at" in row:
            sampled = _num(row["sampled_at"])
            health["snapshot_age_seconds"] = max(health["snapshot_age_seconds"], round(now - sampled, 3))
            if "published_at" in row:
                lag = _num(row["published_at"]) - sampled
                health["publish_delay_seconds"] = max(health["publish_delay_seconds"], round(lag, 3))
        if self.preview:
            try:
                stamp = datetime.fromisoformat(row["preview_at"])
                if stamp.tzinfo is not None and row.get("preview"):
                    age = now - stamp.timestamp()
                    health["preview_age_seconds"] = max(health["preview_age_seconds"], round(age, 3))
                    if 0 <= age < FRESH_SECONDS:
                        return
            except ERRORS:
                pass
            self.preview_misses += 1

    def sample(self, row, *, now, elapsed, cfg, delay_limit):
        self.samples += 1
        if row.get("state") != "recording" or row.get("desired_running") is not True:
            self.issues["not_recording"] += 1
        if row.get("error"):
            self.issues["recorder_error"] += 1
        if not row.get("epoch") or not row.get("shift_id"):
            self.issues["missing_identity"] += 1
        self._health(row, now)
        if _num(row["until"]) <= now:
            self.issues["expired_control"] += 1
        free = _num(row["free_bytes"], count=True)
        self.min_free = free if self.min_free is None else min(free, self.min_free)
        if free <= cfg.reserve_gib * 1024**3:
            self.issues["disk_reserve"] += 1

        counters = {k: _num(row[k], count=True) for k in ("segments", "bytes", "gaps", "restarts", "callback_errors")}
        if self.first is None:
            self.first = counters
            self.epoch = row["epoch"]
            self.shift = row["shift_id"]
            self.progress = elapsed
        else:
            if row["epoch"] != self.epoch or row["shift_id"] != self.shift:
                self.epoch_changes += 1
                self.issues["identity_changed"] += 1
                self.epoch = row["epoch"]
                self.shift = row["shift_id"]
            for k, value in counters.items():
                delta = value - self.last[k]
                if delta < 0:
                    self.issues["counter_reset"] += 1
                if delta > 0 and k in ("gaps", "restarts", "callback_errors"):
                    self.issues[k] += delta
            if counters["segments"] > self.last["segments"]:
                self.progress = elapsed
        self.last = counters
        if elapsed - self.progress > max(30, cfg.segment_seconds * 3):
            self.issues["segment_stall"] += 1
            self.stalls += 1
        observed = datetime.fromisoformat(row["last_frame_at"])
        if observed.tzinfo is not None:
            self.health["progress_age_seconds"] = max(
                self.health["progress_age_seconds"], round(now - observed.timestamp(), 3)
            )
        if observed.tzinfo is None or not -2 <= now - observed.timestamp() <= 15:
            self.issues["frame_clock_or_stall"] += 1

        try:
            a = row["analysis"]
            if a["enabled"] is not True:
                self.analysis_issues["disabled"] += 1
            if a.get("error") or _num(a["failed"], count=True):
                self.analysis_issues["analysis_failure"] += 1
            self.pending = _num(a["pending"], count=True)
            self.max_pending = max(self.max_pending, self.pending)
            self.max_backlog = max(self.max_backlog, _num(a["backlog_seconds"]))
            if self.pending and a.get("oldest_pending_seconds") is None:
                self.analysis_issues["missing_queue_time"] += 1
            for k in ("oldest_pending_seconds", "result_delay_seconds"):
                if a.get(k) is not None:
                    self.max_delay = max(self.max_delay, _num(a[k]))
            frames = _num(a["frames"], count=True)
            if self.samples == 1:
                self.frame_start = frames
            elif frames < self.frames:
                self.analysis_issues["session_reset"] += 1
            self.frames = frames
            if self.max_delay > delay_limit or self.max_backlog > delay_limit:
                self.analysis_issues["delay_exceeded"] = 1
        except ERRORS:
            self.analysis_issues["invalid_analysis"] += 1

    def report(self, duration, delay_limit):
        growth = {k: self.last[k] - self.first[k] if self.last else 0 for k in ("segments", "bytes")}
        capture = self.samples >= 2 and not self.issues and min(growth.values()) > 0
        analyzed = max(0, self.frames - self.frame_start)
        # A pending tail within the delay budget may still be in flight.
        live = (capture and not self.analysis_issues and analyzed > 0
                and analyzed >= max(0, duration - delay_limit) * 25)
        return dict(samples=self.samples, capture_passed=capture, live_analysis_passed=live,
                    segments_added=growth["segments"], bytes_added=growth["bytes"],
                    gaps_added=self.issues["gaps"], restarts=self.issues["restarts"],
                    epoch_changes=self.epoch_changes, stalled_samples=self.stalls,
                    preview_configured=self.preview, preview_misses=self.preview_misses,
                    health_peaks=dict(self.health),
                    min_free_bytes=self.min_free, frames_added=analyzed, pending=self.pending,
                    max_pending=self.max_pending, max_backlog_seconds=self.max_backlog,
                    max_delay_seconds=self.max_delay, issues=dict(self.issues),
                    analysis_issues=dict(self.analysis_issues))


class Endurance:
    """Observe field status at a fixed interval. The sampling clock is monotonic."""
    def __init__(self, config: FieldConfig, *, seconds=DAY, interval=5, max_delay=60):
        if not (1 <= seconds <= 7 * DAY and 1 <= interval <= 30 and 1 <= max_delay <= 3600):
            raise ValueError("Invalid endurance limits")
        self.config = config
        self.seconds, self.interval, self.max_delay = seconds, interval, max_delay
        self.cameras = {c.camera_id: _Camera(c) for c in config.cameras}
        self.start = self.started = None
        self.elapsed = self.samples = 0
        self.issues = Counter()

    def observe(self, snapshot, *, now=None, tick=None):
        now = time.time() if now is None else _num(now)
        tick = time.monotonic() if tick is None else _num(tick)
        if self.start is None:
            self.started, self.start = now, tick
        elapsed = tick - self.start
        if self.samples and (elapsed <= self.elapsed or elapsed - self.elapsed > self.interval * 2 + 2):
            self.issues["sampling_gap"] += 1
        if abs(now - self.started - elapsed) > 3:
            self.issues["clock_change"] += 1
        self.elapsed = max(elapsed, self.elapsed)
        self.samples += 1
        if not isinstance(snapshot, dict) or snapshot.get("online") is not True:
            self.issues["recorder_offline"] += 1
            return
        seen = set()
        data = snapshot.get("cameras")
        for row in data if isinstance(data, list) else []:
            cid = row.get("camera_id") if isinstance(row, dict) else None
            if not isinstance(cid, str) or cid not in self.cameras or cid in seen:
                self.issues["unexpected_camera"] += 1
                continue
            seen.add(cid)
            try:
                self.cameras[cid].sample(row, now=now, elapsed=elapsed, cfg=self.config, delay_limit=self.max_delay)
            except ERRORS:
                self.cameras[cid].issues["invalid_status"] += 1
        for cid in self.cameras.keys() - seen:
            self.cameras[cid].issues["missing_camera"] += 1

    def report(self):
        rows = {cid: c.report(self.elapsed, self.max_delay) for cid, c in self.cameras.items()}
        capture = not self.issues and all(r["capture_passed"] for r in rows.values())
        live = capture and all(r["live_analysis_passed"] for r in rows.values())
        return dict(mode="monitor", source=_source(self.config), samples=self.samples,
                    start_utc=_timestamp(self.started) if self.started is not None else None,
                    duration_seconds=round(self.elapsed, 3), requested_seconds=self.seconds,
                    duration_met=self.elapsed >= self.seconds, max_delay_seconds=self.max_delay,
                    capture_passed=capture, live_analysis_passed=live, issues=dict(self.issues),
                    qualified_24h_capture=False, qualified_24h_live=False, cameras=rows)


def _json(path, maximum=8 * 1024**2):
    if archive._regular(path).st_size > maximum:
        raise ValueError("Oversized pilot data")
    return json.loads(path.read_bytes())


def pilot(home: Path, *, max_delay=60):
    """Evaluate one completed local simulation. No inference or writes to its archive."""
    cfg = load_config(home)
    if _source(cfg) != "simulation" or cfg.archive:
        raise ValueError("Pilot replay requires isolated local sources")
    verified = _json(home / "verified.json")
    if verified["pilot"] != home.name:
        raise ValueError("Pilot ID does not match")
    m = Endurance(cfg, seconds=1, interval=30, max_delay=max_delay)
    trace = home / "observations.jsonl"
    if archive._regular(trace).st_size > 64 * 1024**2:
        raise ValueError("Oversized trace")
    stopped = drained = None
    with trace.open("rb") as stream:
        for raw in stream:
            obs = json.loads(raw)
            if obs["label"].endswith(" stopped"):
                stopped = obs["at"]
            elif obs["label"] == "analysis drained":
                drained = obs
            elif stopped is None:
                m.observe(dict(online=True, cameras=obs["cameras"]), now=obs["at"], tick=obs["at"])
    if stopped is None or drained is None or stopped > drained["at"] or m.samples < 2:
        raise ValueError("Pilot is incomplete")
    pictures = _json(home / "picture-parity.json")
    final = {r["camera_id"]: r for r in drained["cameras"]}
    if not (m.cameras.keys() == verified["cameras"].keys() == pictures.keys() == final.keys()):
        raise ValueError("Camera IDs disagree")
    result = m.report()
    timing = verified["timing"]
    result.update(mode="pilot", requested_seconds=None, duration_met=None, physical_confirmed=False,
                  wall_seconds=_num(timing["wall_seconds"]), drain_seconds=_num(timing["drain_seconds"]),
                  aggregate_fps=_num(timing["aggregate_fps"]), required_fps=25 * len(m.cameras))
    capture = result["capture_passed"] and not verified["media_issues"]
    frames = 0
    for cid, row in result["cameras"].items():
        v, final_row = verified["cameras"][cid], final[cid]
        a = final_row["analysis"]
        passed = (bool(v["segments"]) and v["segments"] == final_row["segments"]
                  and v["packets"] == pictures[cid] > 0 and v["dimensions"] == [1920, 1080]
                  and v["gaps"] == final_row["gaps"] == 0 and final_row["restarts"] == 0
                  and final_row["epoch"] == m.cameras[cid].epoch)
        row["capture_passed"] &= passed
        capture &= passed
        frames += _num(v["frames"], count=True)
        complete = (not a["pending"] and not a["failed"] and v["frames"] == v["packets"] == a["frames"])
        row.update(segments=_num(v["segments"], count=True), recorded_frames=_num(v["packets"], count=True),
                   analyzed_frames=v["frames"], analysis_complete=complete,
                   pending_at_last_active_sample=row.pop("pending"), pending_after_drain=_num(a["pending"], count=True))
        row["live_analysis_passed"] &= passed and complete and _num(v["delay_from_estimated_end_s"]["p100"]) <= max_delay
    if frames != verified["totals"]["frames"]:
        raise ValueError("Verified frame totals disagree")
    result.update(capture_passed=capture, analysis_complete=all(r["analysis_complete"] for r in result["cameras"].values()),
                  frames=frames, live_analysis_passed=capture and result["aggregate_fps"] >= result["required_fps"]
                  and all(r["live_analysis_passed"] for r in result["cameras"].values()))
    return result


def _read_index(directory):
    return closing(sqlite3.connect(archive._index(directory).as_uri() + "?mode=ro", uri=True, timeout=3))


def _head(directory, spec, camera):
    with _read_index(directory) as db:
        identity = db.execute("SELECT camera_identity FROM archive_identity WHERE id=1").fetchone()
        if identity != (camera_identity(spec),):
            raise ValueError("Camera identity changed")
        last = db.execute("""SELECT max(sequence) FROM segments s JOIN epochs e ON e.id=s.epoch
                             WHERE s.epoch=? AND e.shift_id=?""", (camera.epoch, camera.shift)).fetchone()[0]
        if last is None:
            raise ValueError("No sealed segment")
        return last


def _boundary(directory, row):
    segment = archive._segment(directory, row)
    with Path(segment["path"]).open("rb") as media:
        if file_digest(media, "sha256").hexdigest() != segment["sha256"]:
            raise ValueError("Boundary clip changed")
    stream, _, pts, damaged = archive.inspect_h264(str(PROBE), segment["path"], timeout=60)
    if damaged or len(pts) < 2 or pts[-1] <= pts[0]:
        raise ValueError("Invalid boundary media")
    # Match the recorder's startup exception for a first IDR and a second
    # picture one 90 kHz clock tick later. Both pictures still count as evidence.
    if segment["sequence"] == 0 and pts[0] == 0 and .000010 <= pts[1] <= .000012:
        pts = pts[:1] + pts[2:]
    if len(pts) < 2:
        raise ValueError("Insufficient timing samples")
    fps = (len(pts) - 1) / (pts[-1] - pts[0])
    matched = (stream["width"] == 1920 and stream["height"] == 1080 and abs(fps - 25) <= .1
               and all(b - a <= .0601 for a, b in zip(pts, pts[1:])))
    return dict(width=stream["width"], height=stream["height"], fps=round(fps, 3), full_hd_25=matched)


def _archive_check(directory, spec, camera, start):
    """Check continuity of the observed span and inspect the two sealed boundaries."""
    finish = _head(directory, spec, camera)
    if finish <= start:
        raise ValueError("No additional sealed segments")
    query = (camera.epoch, start, finish)
    with _read_index(directory) as db:
        count, duration = db.execute("""SELECT count(*),sum(duration) FROM segments
            WHERE epoch=? AND sequence BETWEEN ? AND ?""", query).fetchone()
        if count != finish - start + 1 or db.execute("""SELECT 1 FROM gaps
                WHERE epoch=? AND sequence BETWEEN ? AND ? LIMIT 1""", query).fetchone():
            raise ValueError("Archive discontinuity")
        bounds = db.execute("""SELECT * FROM segments WHERE epoch=? AND sequence IN (?,?) ORDER BY sequence""",
                            query).fetchall()
    # Close the reader before hashing bytes or launching ffprobe.
    probes = [_boundary(directory, row) for row in bounds]
    if len(probes) != 2:
        raise ValueError("Missing boundary clips")
    return dict(indexed_segments=count, indexed_seconds=round(_num(duration), 6),
                probes=probes, full_hd_25=all(p["full_hd_25"] for p in probes))


def watch(home, *, seconds=DAY, interval=5, max_delay=60, physical_confirmed=False, progress=None):
    """Observe a shift authorized separately by the operator. Never start, extend or stop it."""
    cfg = load_config(home)
    plan = preflight(home, seconds)
    if physical_confirmed and plan["source"] != "private_network":
        raise ValueError("Cannot confirm a simulation as physical")
    monitor = Endurance(cfg, seconds=seconds, interval=interval, max_delay=max_delay)
    root = cfg.archive_root(home)
    interrupted = False
    heads = {}
    try:
        snapshot = status(home)
        monitor.observe(snapshot)
        if not snapshot["online"] or any(c.issues for c in monitor.cameras.values()):
            raise ValueError("Start all streams and wait for sealed media before monitoring")
        for spec in cfg.cameras:
            cid = spec.camera_id
            heads[cid] = _head(root / cid, spec, monitor.cameras[cid])
        if progress:
            progress(monitor.report())
        checkpoint = 60
        while monitor.elapsed < seconds:
            due = monitor.start + min(seconds, monitor.elapsed + interval)
            time.sleep(max(0, due - time.monotonic()))
            try:
                snapshot = status(home)
            except ERRORS:
                snapshot = None
            monitor.observe(snapshot)
            if progress and monitor.elapsed >= checkpoint:
                progress(monitor.report())
                checkpoint += 60
    except KeyboardInterrupt:
        interrupted = True
        monitor.issues["interrupted"] += 1

    report = monitor.report()
    report.update(mode="watch", deployment_id=deployment_id(home, cfg), preflight=plan,
                  physical_confirmed=physical_confirmed, interrupted=interrupted)
    # A partial run and a simulated source can never earn a physical qualification.
    if interrupted:
        return report
    for spec in cfg.cameras:
        cid = spec.camera_id
        row = report["cameras"][cid]
        try:
            media = _archive_check(root / cid, spec, monitor.cameras[cid], heads[cid])
            row["media"] = media
            if not media["full_hd_25"] or media["indexed_seconds"] + 0.001 < seconds:
                row["issues"]["media_format_or_duration"] = 1
        except ERRORS:
            row["issues"]["archive_check_failed"] = 1
        if row["issues"]:
            row["capture_passed"] = row["live_analysis_passed"] = False
            report["capture_passed"] = report["live_analysis_passed"] = False
    if load_config(home).fingerprint != cfg.fingerprint:
        report["issues"]["configuration_changed"] = 1
        report["capture_passed"] = report["live_analysis_passed"] = False
    qualified = (physical_confirmed and plan["preflight_passed"] and report["duration_met"]
                 and seconds >= DAY and report["capture_passed"])
    report.update(qualified_24h_capture=qualified, qualified_24h_live=qualified and report["live_analysis_passed"])
    return report
