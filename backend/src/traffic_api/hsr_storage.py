"""Read-only HSR storage planning. Never create an archive or a project during preflight."""

from contextlib import closing
import math
import os
from pathlib import Path
import shutil
import sqlite3
import time

from dataset_tools.paths import _absolute_path_without_reparse
from .field_export import NotReady
from .field_media_archive import _index
from .hsr_project import capture_margins, clock_windows


ZIP_ALLOWANCE = 64 * 1024**2  # Same minimum headroom as the package writer.
# Indexed drafts have no MP4 payload. Limit the report streams and finished ZIP
# to 8 GiB each, plus 8 GiB headroom for workbook, counters and scratch files.
INDEX_ZIP_LIMIT = 8 * 1024**3
INDEX_SCRATCH = 2 * INDEX_ZIP_LIMIT
RECORDING_SHORTFALL = "Insufficient recording space for all remaining HSR windows and the disk reserve."


def _volume(path):
    """Find the existing ancestor without following a redirect or inventing a drive."""
    if not path.is_absolute() or ".." in path.parts or str(path).startswith("\\\\"):
        raise ValueError("Use an absolute local directory.")
    while True:
        try:
            path.lstat()
            break
        except FileNotFoundError:
            if path == path.parent:
                raise
            path = path.parent
    folder = _absolute_path_without_reparse(path)
    return folder.stat().st_dev, shutil.disk_usage(folder).free


def _destination(path):
    target = Path(path).absolute()
    if (os.path.lexists(target) or not target.parent.is_dir() or ":" in target.name
            or not target.name or target.name.endswith((" ", ".")) or target.is_reserved()):
        raise ValueError("Choose a new file under an existing local directory.")
    return target.parent


def _existing(archive, cameras):
    """Count indexed bytes once. Their disk allocation is already absent from free space."""
    total = 0
    for cid in cameras:
        directory = archive / cid
        if not os.path.lexists(directory):
            continue
        path = _index(directory)
        if not path.exists():
            if any(directory.iterdir()):
                raise ValueError("Unindexed camera directory")
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            size, invalid = db.execute(
                "SELECT coalesce(sum(size),0),count(*) FILTER("
                "WHERE typeof(size)!='integer' OR size<=0) FROM segments"
            ).fetchone()
            if invalid:
                raise ValueError("Missing recording size")
            total += size
    return total


def planned_bytes(plan, config):
    cameras = {c.camera_id: c for c in config.cameras} if config else {}
    return math.ceil(sum(
        ((end - start).total_seconds() + sum(capture_margins(spec))) * spec.max_mbps * 125000
        for site in plan.sites if (spec := cameras.get(site.camera_id))
        for start, end in plan.windows(site)
    ))


def _remaining(plan, config, now):
    # Use the very same corrected open/close times as the scheduler, including re-arming.
    cameras = {c.camera_id: c for c in config.cameras}
    return math.ceil(sum(
        max(0, interval.ending - max(now, interval.opening)) * spec.max_mbps * 125000
        for site in plan.sites if (spec := cameras.get(site.camera_id))
        for interval in clock_windows(plan, site, spec)
    ))


def _allowance(raw):
    return (raw * 6 + 4) // 5


def require_recording_space(home, plan, config, now):
    """Only the recording volume governs arming. Each window still has a live admission check."""
    needed = _allowance(_remaining(plan, config, now)) + config.reserve_gib * 1024**3
    try:
        _, free = _volume(config.archive_root(home))
    except (OSError, ValueError):
        raise NotReady("Check the recording volume before arming the schedule.") from None
    if free < needed:
        raise NotReady(RECORDING_SHORTFALL)


def storage_report(home, plan, config, destination=None, *, now=None, export=False, media=True):
    """Project the whole campaign, or check only an immediate draft export.

    A browser cannot tell us where a user will save a download. Treat it as a
    second local copy and retain that uncertainty in the response.
    """
    reserve = (config.reserve_gib if config else 10) * 1024**3
    cameras = {s.camera_id for s in plan.sites if s.camera_id}
    issues = []
    planned = planned_bytes(plan, config)
    indexed = True
    remaining = existing = 0
    archive = None
    if cameras and (not export or media):
        if not config or not cameras.issubset(c.camera_id for c in config.cameras):
            issues.append("Assign every video site before relying on the storage estimate.")
        elif not export:
            try:
                remaining = _remaining(plan, config, time.time() if now is None else now)
                if not remaining:
                    issues.append("All recording windows have elapsed. Update survey dates before sizing a new campaign.")
            except (ValueError, KeyError, OverflowError):
                remaining = planned
                issues.append("Confirm the camera schedule. The estimate includes every window.")
        if config:
            try:
                archive = config.archive_root(home)
                existing = _existing(archive, cameras)
            except (ValueError, OSError, sqlite3.Error):
                indexed = False
                issues.append("Check the camera archive indexes. Existing video size is unverified.")
    recording = _allowance(remaining)
    # Count every indexed clip for sizing, even if the final ZIP selects a subset.
    video = max(existing + remaining, 0 if export else planned) if media else 0
    staged = video + ZIP_ALLOWANCE
    volumes = {}
    shortfall = None

    def allocate(role, path, amount):
        nonlocal shortfall
        try:
            device, free = _volume(path) if path else (role, None)
        except (OSError, ValueError):
            device, free = role, None
        if free is None:
            issues.append(f"Check the {role} volume and available space.")
        elif role == "recording":
            shortfall = max(0, amount + reserve - free)
        item = volumes.setdefault(device, dict(roles=[], free_bytes=free, required_bytes=reserve))
        if free is not None:
            item["free_bytes"] = min(item["free_bytes"], free)
        item["roles"].append(role)
        item["required_bytes"] += amount

    if cameras and not export:
        allocate("recording", archive, recording)
    allocate("staging", plan.storage(home), staged)
    if destination is None:
        folder = home
        issues.append("Download location unknown. The estimate assumes a second ZIP on the project volume.")
    else:
        try:
            folder = _destination(destination)
        except (OSError, ValueError):
            folder = None
            issues.append("Choose a new destination file under an existing local directory.")
    allocate("destination", folder, staged)
    status = "unverified" if issues else "estimated"
    # Same volume measurements and future recordings, but no additional media
    # copies. Charge the scratch space once on the project volume. Each volume
    # retains the same configured disk reserve, including a distinct destination.
    index_status = status
    index_volumes = []
    for item in volumes.values():
        roles = item["roles"]
        free = item["free_bytes"]
        required = (reserve + (recording if "recording" in roles else 0)
                    + (INDEX_SCRATCH + INDEX_ZIP_LIMIT if "staging" in roles else 0)
                    + (INDEX_ZIP_LIMIT if "destination" in roles else 0))
        index_gap = None if free is None else max(0, required - free)
        if index_gap:
            index_status = "insufficient"
        index_volumes.append(dict(roles=roles, free_bytes=free, required_bytes=required,
                                  shortfall_bytes=index_gap))
        free = item["free_bytes"]
        gap = None if free is None else max(0, item["required_bytes"] - free)
        item["shortfall_bytes"] = gap
        if gap:
            status = "insufficient"
            roles = ", ".join(item["roles"])
            issues.append(f"Insufficient space for {roles} and the disk reserve.")
    # A separate backup has no selected destination here. Report the media floor
    # without charging it to a guessed drive or assuming older recordings expire.
    backup_video = max(planned, existing + remaining) if indexed else None
    return dict(status=status, planned_bytes=planned, recording_bytes=recording,
                backup_video_bytes=backup_video, automatic_deletion=False,
                retention_notice="Retain sealed originals. Budget a separate verified backup plus catalogs and logs.",
                recording_shortfall_bytes=shortfall, existing_bytes=existing,
                staged_zip_bytes=staged, destination_bytes=staged, reserve_bytes=reserve,
                volumes=list(volumes.values()), issues=issues,
                index_delivery=dict(status=index_status, volumes=index_volumes,
                                    scratch_bytes=INDEX_SCRATCH, zip_limit_bytes=INDEX_ZIP_LIMIT,
                                    includes_video=False))


def with_storage(report, home, plan, config, destination=None):
    """Surface the recording gate without conflating draft export space with arming."""
    estimate = storage_report(home, plan, config, destination)
    report["storage"] = estimate
    if estimate["recording_shortfall_bytes"]:
        report["schedule_ready"] = False
        report["message"] = (report["message"] + " " + RECORDING_SHORTFALL).strip()
    elif estimate["recording_shortfall_bytes"] is None and estimate["planned_bytes"]:
        report["schedule_ready"] = False
        report["message"] = (report["message"] + " Check the recording volume before arming.").strip()
    return report


def require_export_space(home, plan, config, media, destination=None, *, index=False):
    if media and index:
        raise NotReady("Choose either the video index or the full video ZIP.")
    report = storage_report(home, plan, config, destination, export=True, media=media)
    if index:
        if any(v["shortfall_bytes"] != 0 for v in report["index_delivery"]["volumes"]):
            raise NotReady("Check available space for the video index, work files, ZIP copies and reserve.")
        return
    if any(v["shortfall_bytes"] != 0 for v in report["volumes"]):
        raise NotReady("Check staging and destination storage for both ZIP copies and the disk reserve.")


def check_copy(archive, home, config, destination=None):
    """Recheck actual bytes after staging. The staging allocation is now reflected in free space."""
    size = archive.seek(0, os.SEEK_END)
    archive.seek(0)
    folder = _destination(destination) if destination is not None else home
    _, free = _volume(folder)
    if free < size + (config.reserve_gib if config else 10) * 1024**3:
        raise NotReady("Insufficient space for the finished ZIP copy and disk reserve.")
