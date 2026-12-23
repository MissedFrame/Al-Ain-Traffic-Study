"""Bounded, opt-in camera commissioning and offline review of endurance evidence."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import math
from pathlib import Path
import subprocess
import time

ROOT = Path(__file__).resolve().parents[3]
CLOCK_VALID_SECONDS = 72 * 3600
MAX_UNCERTAINTY_MS = 100
MAX_PROBE_AGE = 3600


def _decode(url, sample):
    """Runs only in the pinned CPU environment. Retain measurements, never images."""
    import av

    options = dict(rtsp_transport="tcp", allowed_media_types="video", protocol_whitelist="rtsp,tcp,tls,rtp",
                   analyzeduration="1000000", probesize="524288")
    with av.open(url, format="rtsp", options=options, timeout=(5, 5)) as source:
        stream = source.streams.video[0]
        stream.thread_count = 1
        first = previous = size = None
        max_gap = 0.0
        count = 0
        for index, frame in enumerate(source.decode(stream)):
            stamp = frame.time
            # A TCP reader attaching precisely on the initial IDR may receive
            # that one picture before FFmpeg establishes the RTP time base.
            # Start a complete timed sample on the next frame in that case.
            if index == 0 and stamp is None and frame.key_frame and not frame.is_corrupt:
                continue
            if stamp is None or not math.isfinite(stamp) or frame.is_corrupt:
                raise ValueError("Invalid decoded frame")
            count += 1
            if first is None:
                first, size = stamp, (frame.width, frame.height)
            else:
                if stamp <= previous or size != (frame.width, frame.height):
                    raise ValueError("Changed format or invalid timestamps")
                max_gap = max(max_gap, stamp - previous)
            previous = stamp
            if stamp - first >= sample - 0.0001:
                return dict(width=size[0], height=size[1], h264=stream.codec_context.name == "h264",
                            frames=count, media_seconds=round(stamp - first, 6),
                            fps=round((count - 1) / (stamp - first), 4), max_gap_seconds=round(max_gap, 6))
    raise ValueError("Stream ended early")


def _worker():
    # Direct execution uses the isolated PyAV environment without importing the backend.
    try:
        request = json.loads(input())
        print(json.dumps(_decode(request["url"], request["sample"]), allow_nan=False))
    except Exception:
        # FFmpeg errors may contain the entire RTSP URL or vendor response.
        raise SystemExit(1) from None


if __name__ == "__main__":
    _worker()
    raise SystemExit()


from . import desktop_endurance as endurance
from .field_store import load_config
from .python_runtime import environment_python, python_command

VISION = environment_python(ROOT / "vision-openvino/.venv")


def _measure(url, sample):
    if not url:
        return dict(error="not_configured")
    try:
        result = subprocess.run(
            python_command(VISION, [str(Path(__file__).resolve())]), cwd=ROOT,
            input=json.dumps(dict(url=url, sample=sample)).encode("ascii"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=sample + 12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True,
        )
        data = json.loads(result.stdout)
        # Only export numeric properties and the H.264 indicator.
        if type(data["h264"]) is not bool:
            raise ValueError("Invalid codec indicator")
        return dict(h264=data["h264"], **{
            key: endurance._num(data[key], count=key in ("width", "height", "frames"))
            for key in ("width", "height", "frames", "media_seconds", "fps", "max_gap_seconds")
        })
    except subprocess.TimeoutExpired:
        return dict(error="timeout")
    except (*endurance.ERRORS, RuntimeError):
        return dict(error="connection_or_decode_failed")


def _stream_issues(row, sample):
    issues = []
    for key in ("main", "sub"):
        stream = row[key]
        if stream.get("error"):
            code = stream["error"]
            if code not in ("timeout", "not_configured", "connection_or_decode_failed"):
                code = "invalid_measurement"
            issues.append(f"{key}_{code}")
            continue
        width, height, frames = (endurance._num(stream[k], count=True) for k in ("width", "height", "frames"))
        duration, fps, gap = (endurance._num(stream[k]) for k in ("media_seconds", "fps", "max_gap_seconds"))
        if (not width or not height or frames < 2 or duration < sample - .0001 or not fps or not gap
                or abs((frames - 1) / duration - fps) > .001 or gap + .00001 < duration / (frames - 1)):
            issues.append(f"{key}_invalid_sample")
        if key == "main":
            if stream["h264"] is not True:
                issues.append("main_requires_h264")
            if (width, height) != (1920, 1080):
                issues.append("main_requires_full_hd")
            if abs(fps - 25) > .1 or gap > .0601:
                issues.append("main_requires_continuous_25fps")
    return issues


def _site_issues(spec, start, seconds):
    issues = []
    if not spec.calibration_id:
        issues.append("missing_calibration")
    if not spec.line and not spec.movement:
        issues.append("missing_counting_geometry")
    if not spec.sync_checked_at or spec.clock_offset_ms is None or spec.sync_uncertainty_ms is None:
        issues.append("missing_clock_measurement")
    else:
        checked = datetime.fromisoformat(spec.sync_checked_at).timestamp()
        if checked > start or checked + CLOCK_VALID_SECONDS < start + seconds:
            issues.append("clock_outside_window")
        if spec.sync_uncertainty_ms > MAX_UNCERTAINTY_MS:
            issues.append("clock_uncertainty_too_high")
    return issues


def probe(home, *, sample=3, parallel=2, seconds=endurance.DAY, physical_confirmed=False):
    """Open configured streams over TCP, without recorder, inference or archive writes."""
    if not (type(sample) is int and 1 <= sample <= 30 and type(parallel) is int and 1 <= parallel <= 10):
        raise ValueError("Invalid sample limits")
    cfg = load_config(home)
    plan = endurance.preflight(home, seconds)
    source = endurance._source(cfg)
    if plan["deployment_id"] != endurance.deployment_id(home, cfg):
        raise ValueError("Configuration changed during preflight")
    if source != ("private_network" if physical_confirmed else "simulation"):
        raise ValueError("Select either a loopback exercise or explicitly confirmed physical cameras")
    started = time.time()
    with ThreadPoolExecutor(max_workers=parallel * 2) as pool:
        jobs = {c.camera_id: {k: pool.submit(_measure, getattr(c, k), sample) for k in ("main", "sub")}
                for c in cfg.cameras}
    finished = time.time()
    if finished < started or load_config(home).fingerprint != cfg.fingerprint:
        raise ValueError("Clock or configuration changed during probe")
    rows = {}
    for c in cfg.cameras:
        row = {k: task.result() for k, task in jobs[c.camera_id].items()}
        row.update(calibrated=bool(c.calibration_id), clock_offset_ms=c.clock_offset_ms,
                   sync_uncertainty_ms=c.sync_uncertainty_ms, clock_observed=bool(c.sync_checked_at),
                   stream_issues=_stream_issues(row, sample), site_issues=_site_issues(c, finished, seconds))
        rows[c.camera_id] = row
    passed = all(not row["stream_issues"] for row in rows.values())
    shift_required = endurance._capacity(cfg, cfg.shift_hours * 3600)
    issues = _deployment_issues(cfg, seconds, physical_confirmed, plan)
    ready = passed and not issues and plan["preflight_passed"] and all(not row["site_issues"] for row in rows.values())
    return dict(mode="probe", source=source, physical_confirmed=physical_confirmed, preflight=plan,
                sample_seconds=sample, start_utc=endurance._timestamp(started), end_utc=endurance._timestamp(finished),
                streams_passed=passed, ready_for_watch=ready, shift_required_bytes=shift_required, cameras=rows, issues=issues,
                qualified_24h_capture=False, qualified_24h_live=False)


def _deployment_issues(cfg, seconds, physical, plan):
    issues = []
    # The recorder must seal its first segment before watch begins.
    if physical and cfg.shift_hours * 3600 < seconds + max(60, 2 * cfg.segment_seconds):
        issues.append("insufficient_shift_margin")
    if physical and endurance._num(plan["archive_free_bytes"], count=True) < endurance._capacity(cfg, cfg.shift_hours * 3600):
        issues.append("insufficient_full_shift_budget")
    return issues


def _read_report(path):
    from dataset_tools.paths import _absolute_path_without_reparse

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate evidence key")
        return result

    _absolute_path_without_reparse(path.parent)
    if path.suffix.lower() != ".json" or ":" in path.name or endurance.archive._regular(path).st_size > 1024**2:
        raise ValueError("Invalid evidence file")
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def _stamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Missing evidence time zone")
    return stamp.timestamp()


def _plan_ok(plan, cfg, seconds):
    required = endurance._capacity(cfg, seconds)
    return (plan["mode"] == "preflight" and plan["preflight_passed"] is True and plan["issues"] == []
            and plan["all_previews_configured"] is True and plan["missing_tools"] == []
            and plan["duration_seconds"] == seconds and plan["budget_passed"] is True
            and plan["required_bytes"] == required and endurance._num(plan["archive_free_bytes"], count=True) >= required
            and plan["shift_limit_seconds"] == cfg.shift_hours * 3600 >= seconds)


def _watch_issues(row, cfg, seconds, samples, elapsed, delay):
    issues = []
    if (row["capture_passed"] is not True or row["issues"] != {} or row["samples"] != samples
            or endurance._num(row["segments_added"], count=True) < 1 or endurance._num(row["bytes_added"], count=True) < 1
            or endurance._num(row["min_free_bytes"], count=True) <= cfg.reserve_gib * 1024**3
            or any(endurance._num(row[k], count=True) for k in ("gaps_added", "restarts", "epoch_changes", "stalled_samples"))):
        issues.append("recording_failed")
    if row["preview_configured"] is not True or endurance._num(row["preview_misses"], count=True):
        issues.append("preview_unavailable")
    media = row.get("media")
    if (not media or media["full_hd_25"] is not True or endurance._num(media["indexed_segments"], count=True) < 2
            or endurance._num(media["indexed_seconds"]) + .001 < seconds or len(media["probes"]) != 2
            or not all(p["full_hd_25"] is True and (p["width"], p["height"]) == (1920, 1080)
                       and abs(endurance._num(p["fps"]) - 25) <= .1 for p in media["probes"])):
        issues.append("missing_or_invalid_archive")
    frames = endurance._num(row["frames_added"], count=True)
    if (row["live_analysis_passed"] is not True or row["analysis_issues"] != {} or not frames
            or frames < (elapsed - delay) * 25 or endurance._num(row["max_delay_seconds"]) > delay
            or endurance._num(row["max_backlog_seconds"]) > delay):
        issues.append("live_analysis_failed")
    return issues


def assess(home, probe_path, watch_path):
    """Compare local evidence only. A passing exercise never counts as physical deployment."""
    cfg = load_config(home)
    source = endurance._source(cfg)
    deployment = endurance.deployment_id(home, cfg)
    physical = source == "private_network"
    ids = {c.camera_id for c in cfg.cameras}
    checks, watch = _read_report(probe_path), _read_report(watch_path)
    plans = (checks["preflight"], watch["preflight"])
    if (source == "mixed" or checks["mode"] != "probe" or watch["mode"] != "watch"
            or any(r["source"] != source or r["cameras"].keys() != ids for r in (checks, watch, *plans))
            or any(r["deployment_id"] != deployment for r in (watch, *plans))
            or any(r["physical_confirmed"] is not physical for r in (checks, watch))):
        raise ValueError("Reports do not match the campaign or source type")
    seconds = endurance._num(watch["requested_seconds"], count=True)
    sample = endurance._num(checks["sample_seconds"], count=True)
    elapsed = endurance._num(watch["duration_seconds"])
    samples = endurance._num(watch["samples"], count=True)
    delay = endurance._num(watch["max_delay_seconds"])
    if not (1 <= seconds <= 7 * endurance.DAY and 1 <= sample <= 30 and 1 <= delay <= 3600):
        raise ValueError("Invalid evidence limits")
    ended, started = _stamp(checks["end_utc"]), _stamp(watch["start_utc"])
    issues = _deployment_issues(cfg, seconds, physical, plans[0])
    if not (_stamp(checks["start_utc"]) <= ended <= started <= ended + MAX_PROBE_AGE
            and started + elapsed <= time.time() + 3):
        issues.append("stale_or_out_of_order_evidence")
    if not all(_plan_ok(plan, cfg, seconds) for plan in plans):
        issues.append("preflight_failed")
    if checks["streams_passed"] is not True or checks["issues"] or (physical and checks["ready_for_watch"] is not True):
        issues.append("probe_failed")
    if (watch["duration_met"] is not True or elapsed < seconds or watch["interrupted"] is not False
            or watch["issues"] != {} or watch["capture_passed"] is not True or samples < 2
            or elapsed > (samples - 1) * 62):  # Maximum accepted polling gap in Endurance.
        issues.append("watch_failed")
    rows = {}
    for spec in cfg.cameras:
        cid = spec.camera_id
        measurement, observation = checks["cameras"][cid], watch["cameras"][cid]
        stream_issues = _stream_issues(measurement, sample)
        site_issues = _site_issues(spec, started, elapsed)
        if measurement["stream_issues"] and not stream_issues:
            stream_issues.append("reported_stream_failure")
        if measurement["site_issues"] and not site_issues:
            site_issues.append("reported_site_failure")
        problems = _watch_issues(observation, cfg, seconds, samples, elapsed, delay)
        capture = (not stream_issues and (not physical or not site_issues)
                   and not any(issue != "live_analysis_failed" for issue in problems))
        rows[cid] = dict(stream_issues=stream_issues, site_issues=site_issues, watch_issues=problems,
                         capture_passed=capture, live_analysis_passed=capture and not problems)
    day = physical and seconds >= endurance.DAY
    if day and watch["qualified_24h_capture"] is not True:
        issues.append("unqualified_physical_watch")
    capture = not issues and all(r["capture_passed"] for r in rows.values())
    live = (capture and watch["live_analysis_passed"] is True
            and all(r["live_analysis_passed"] for r in rows.values())
            and (not day or watch["qualified_24h_live"] is True))
    return dict(mode="assessment", source=source, physical_confirmed=physical, camera_count=len(rows),
                duration_seconds=elapsed, max_delay_seconds=delay, issues=issues, cameras=rows,
                capture_passed=capture, live_analysis_passed=live,
                qualified_24h_capture=day and capture, qualified_24h_live=day and live)
