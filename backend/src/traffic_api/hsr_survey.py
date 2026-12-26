"""Project-wide coverage and handover, using audited final classes per tracker session."""

from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import datetime, timedelta
import json
import tempfile
import time
from zipfile import ZipFile

from . import field_export as review, field_media_archive as archive
from .field_store import FieldStore, HEARTBEAT_LIMIT
from .field_workload import protected_export
from .field_movements import field_routes, survey_settings
from .hsr_project import DUBAI, QUARTER, clock_windows, effective_class, load_plan, quarter
from .hsr_schedule import armed, ready_windows
from .hsr_reporting import atc_rows, atc_status, build_package, import_atc
from .hsr_package import json_bytes
from .hsr_submission import checklist, video_checks
from .hsr_storage import INDEX_ZIP_LIMIT
from . import hsr_video_index


def ingest(home, site_id, data, filename):
    plan, _ = load_plan(home)
    site = next((s for s in plan.sites if s.id == site_id and s.kind == "ATC"), None)
    if not site:
        raise ValueError("Choose a tube link from this project.")
    return import_atc(
        plan.storage(home),
        data,
        source_name=filename,
        allowed_links={site_id},
        allowed_directions=set(site.directions),
        column_map=plan.tube_columns,
    )


def coverage(spans, duration=900):
    """Half-open spans clipped to a quarter. Flag gaps and overlaps, even across sessions."""
    if not spans:
        return "missing"
    cursor = 0
    for left, right, broken in sorted(spans):
        if broken or abs(left - cursor) > 0.001:
            return "partial"
        cursor = right
    return "complete" if cursor >= duration - 0.001 else "partial"


def routes(spec):
    if not spec or not spec.movement:
        return {}
    entries = field_routes(spec.movement)
    # Short, unique, stable row keys. Route descriptions are kept in the site register.
    return {(r["origin"], r["destination"]): f"R{i:03} {r['turn']}" for i, r in enumerate(entries, 1)}


def _record(stream, row):
    stream.write((json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n").encode())


def _video(home, config, site, spec, starts, windows, files, streams, problems, video_mapping):
    cid = site.camera_id
    spans = defaultdict(list)
    quality = {}
    pairs = routes(spec)
    staged = defaultdict(list)
    gaps = 0
    incomplete = False
    if (
        not spec
        or spec.site != site.id
        or not pairs
        or spec.movement["kind"] != ("turning" if site.kind == "TMC" else "weaving")
    ):
        problems.append("Complete the movement plan to export this site.")
        return spans, Counter(), True
    if not (home / "field.sqlite3").exists():
        return spans, Counter(), False
    settings = survey_settings(spec.model_dump())
    store = FieldStore(home)
    folder = config.archive_root(home) / cid
    margin = timedelta(seconds=spec.movement.get("max_travel_seconds", 120))
    lead = defaultdict(list)
    lead_sessions = defaultdict(set)
    with store.db() as db:
        if streams:
            review._check_idle(db, cid)
        service = db.execute("SELECT config,updated FROM service WHERE id=1").fetchone()
        if not service or not config.matches_catalog(service["config"], offline=service["updated"] == 0):
            problems.append("Restart Field Cameras with the active configuration.")
            return spans, Counter(), True
        # Newly scheduled shifts retain the exact calibration selected before capture.
        # Archives made before this column existed still use their original binding.
        frozen = {}
        if "clock" in {r[1] for r in db.execute("PRAGMA table_info(hsr_runs)")}:
            expected = {w.start.isoformat(): w.evidence() for w in windows}
            for shift, raw in db.execute(
                "SELECT shift,clock FROM hsr_runs WHERE camera=? AND shift IS NOT NULL AND clock IS NOT NULL",
                (cid,),
            ):
                saved = json.loads(raw)
                if expected.get(saved["start"]) != saved:
                    problems.append("The clock plan differs from a scheduled recording. Restore its original check.")
                    return spans, Counter(), True
                frozen[shift] = saved["start"]
        rows = db.execute(
            """SELECT camera,epoch,seq,started,seconds,state,shift_id,discontinuity,
               sha,result FROM segments WHERE camera=? ORDER BY coalesce(archive_id,id),id""",
            (cid,),
        )
        for row in rows:
            recorded_at = review._utc(row["started"]).astimezone(DUBAI)
            raw_start = recorded_at.timestamp()
            matches = [w for w in windows if raw_start < w.ending and raw_start + row["seconds"] > w.opening]
            if not matches:
                continue
            shift = review._scope(row)
            if len(matches) != 1 or shift in frozen and frozen[shift] != matches[0].start.isoformat():
                problems.append("A recording spans conflicting survey clock periods.")
                return spans, Counter(), True
            window = matches[0]
            offset = timedelta(milliseconds=window.offset_ms or 0)
            uncertainty = timedelta(milliseconds=window.uncertainty_ms or 0)
            at = recorded_at + offset
            end = at + timedelta(seconds=row["seconds"])
            bins = []
            start = quarter(at)
            while start < end:
                if start in starts:
                    bins.append(start)
                start += QUARTER
            result = json.loads(row["result"]) if row["state"] == "done" else None
            if (
                not result
                or result.get("movement_config") != spec.movement
                or any(result.get(k) != v for k, v in settings.items() if k != "movement")
            ):
                incomplete = True
                continue
            session = result["session_id"]
            quality[session] = result["movement_quality"]
            left = window.start - margin
            if at < window.start and end > left:
                lead[window.start].append((
                    max(0, (at - left).total_seconds()),
                    min(margin.total_seconds(), (end - left).total_seconds()),
                    bool(row["discontinuity"] and left <= at),
                ))
                lead_sessions[window.start].add(session)
            if at <= window.start < end:
                lead_sessions[window.start].add(session)
            if row["discontinuity"]:
                gaps += 1
            for start in bins:
                spans[start].append(
                    (
                        max(0, (at - start).total_seconds()),
                        min(900, (end - start).total_seconds()),
                        bool(row["discontinuity"] and start <= at),
                    )
                )
            if not streams:
                continue
            staged.setdefault(shift, [])
            sid = dict(
                location_id=site.id,
                camera_id=cid,
                shift_id=shift,
                session_id=session,
                epoch=row["epoch"],
                sequence=row["seq"],
                clock_offset_ms=window.offset_ms,
                sync_uncertainty_ms=window.uncertainty_ms,
                sync_checked_at=window.checked_at,
                clock_reference=window.reference,
            )
            name = f"{cid}/{row['epoch']}/{archive._name(row['seq'])}"
            path = archive._folder(folder, row["epoch"]) / archive._name(row["seq"])
            size = archive._regular(path).st_size
            if files is not None:
                files[name] = path, row["sha"]
            _record(
                streams["segments"],
                dict(
                    **sid,
                    file=name,
                    size_bytes=size,
                    sha256=row["sha"],
                    start_local=at.isoformat(),
                    duration_seconds=row["seconds"],
                    discontinuity=bool(row["discontinuity"]),
                    provenance={
                        key: result.get(key)
                        for key in (
                            "worker_id",
                            "policy_id",
                            "policy_sha256",
                            "profile",
                            "detector_sha256",
                            "model_sha256",
                            "software_sha256",
                        )
                    },
                ),
            )
            clock = review._utc(result["session_started_at"]).astimezone(DUBAI) + offset
            for gate in result["gate_events"]:
                instant = clock + timedelta(microseconds=gate["elapsed_us"])
                _record(streams["gates"], dict(**sid, local_time=instant.isoformat(), gate_event=gate))
            for event in result["movements"]:
                entry = clock + timedelta(microseconds=event["entry_elapsed_us"])
                exit_at = clock + timedelta(microseconds=event["exit_elapsed_us"])
                if quarter(exit_at) not in starts and not (
                    site.kind == "OD" and (
                        quarter(exit_at - uncertainty) in starts or quarter(exit_at + uncertainty) in starts
                    )
                ):
                    continue
                if exit_at < window.start - uncertainty or exit_at >= window.end + uncertainty:
                    raise review.NotReady("A movement does not match its source recording's clock window.")
                pair = (event["origin"], event["destination"])
                if pair not in pairs or exit_at <= entry or exit_at - entry > margin:
                    raise review.NotReady("Invalid or duplicate movement in camera evidence.")
                staged[shift].append(streams["buffer"].tell())
                _record(
                    streams["buffer"],
                    {
                        **sid,
                        **event,
                        "kind": site.kind,
                        "movement": pairs[pair],
                        "start_local": quarter(exit_at).isoformat(),
                        "entry_local": entry.isoformat(),
                        "uncertain_quarter": not window.valid
                        or quarter(exit_at - uncertainty) != quarter(exit_at + uncertainty),
                        "exit_local": exit_at.isoformat(),
                    },
                )
    for window in windows:
        first = window.start
        if spans[first] and (coverage(lead[first], margin.total_seconds()) != "complete"
                             or len(lead_sessions[first]) != 1):
            spans[first].append((0, 0, True))
            problems.append(f"Review entry footage before {first.isoformat()} for the full traversal time.")
    if incomplete:
        problems.append("Incomplete analysis or mismatched geometry. Finish the queue and verify the site.")
    if gaps:
        problems.append(f"{gaps} recording discontinuities need review.")
    total = Counter()
    for q in quality.values():
        total.update(q)
    if streams:
        if incomplete:
            raise review.NotReady("Finish in-window analysis and verify movement calibration before export.")
        for shift, events in staged.items():
            with review.frozen(home, cid, shift) as (table, _):
                table.execute(
                    "CREATE TABLE movement_ids(session TEXT,tid INTEGER,ordinal INTEGER,PRIMARY KEY(session,tid,ordinal))"
                )
                for position in events:
                    streams["buffer"].seek(position)
                    event = json.loads(streams["buffer"].readline())
                    if not table.execute(
                        "INSERT OR IGNORE INTO movement_ids VALUES(?,?,?)",
                        (event["session_id"], event["track_id"], event["movement_index"]),
                    ).rowcount:
                        raise review.NotReady("Duplicate movement in the survey evidence.")
                    track = table.execute(
                        "SELECT auto,itc_auto,native_label,itc_reason,native_votes,manual,revision,"
                        "reviewer,reviewer_evidence,conflict,reason,support FROM tracks WHERE session=? AND tid=?",
                        (event["session_id"], event["track_id"]),
                    ).fetchone()
                    if not track:
                        raise review.NotReady("Movement requires a verified source track.")
                    event.update(dict(track))
                    event["study_class"] = effective_class(event, video_mapping)
                    total["uncertain_quarters"] += int(event["uncertain_quarter"])
                    total["unreviewed_movements"] += int(not track["revision"])
                    total["unknown_movements"] += int(event["study_class"] == "UNKNOWN")
                    _record(streams["events"], event)
                for r in table.execute("SELECT * FROM revisions ORDER BY session,tid,revision"):
                    _record(streams["reviews"], dict(camera_id=cid, shift_id=shift, **dict(r)))
    return spans, total, incomplete


def collect(home, plan, config, *, streams=None, files=None):
    now = datetime.now(DUBAI)
    errors = plan.problems(config)
    cameras = {s.camera_id: s for s in config.cameras} if config else {}
    service_online = enabled = False
    capturing = False
    if (home / "field.sqlite3").exists():
        with FieldStore(home).db() as db:
            service = db.execute("SELECT * FROM service WHERE id=1").fetchone()
            service_online = bool(
                config
                and service
                and service["config"] == config.fingerprint
                and 0 <= time.time() - service["updated"] < HEARTBEAT_LIMIT
            )
            enabled = bool(armed(db))
            for (cid,) in db.execute("SELECT camera FROM controls"):
                try:
                    review._check_idle(db, cid)
                except review.NotReady:
                    capturing = True
    tube = defaultdict(set)
    observed = set()
    in_scope_codes = set()
    for row in atc_rows(plan.storage(home)):
        tube[row["link_id"], row["start_local"], row["direction"]].add(row["vehicle_class"])
        observed.add(row["vehicle_class"])
    required = set(plan.mapping.tube_classes) or observed
    excluded = plan.itc.excluded()
    intervals = []
    rows = []
    windows = set()
    blocked = False
    for site in plan.sites:
        starts = list(plan.quarters(site))
        times = list(plan.windows(site))
        if site.camera_id:
            windows.update(times)
        issues = [e for e in errors if e.startswith(site.id + " ")]
        item = site.model_dump(exclude_none=True)
        item.update(expected=len(starts), issues=issues, complete=0, missing=0, partial=0)
        upcoming = next((a for a, b in times if b > now), None)
        if upcoming:
            item["next_window"] = upcoming.isoformat()
        if site.kind == "ATC":
            for start in starts:
                states = []
                for direction in site.directions:
                    found = tube.pop((site.id, start.isoformat(), direction), set())
                    if (site.id, start.isoformat(), direction) in excluded:
                        found = set()
                        item["excluded_quarters"] = item.get("excluded_quarters", 0) + 1
                    in_scope_codes.update(found)
                    state = "missing" if not found else "complete" if required <= found else "partial"
                    states.append(state)
                    if streams:
                        intervals.append(
                            dict(
                                kind="ATC",
                                location_id=site.id,
                                movement=direction,
                                start_local=start.isoformat(),
                                coverage=state,
                            )
                        )
                item[states[0] if len(set(states)) == 1 else "partial"] += 1
        else:
            spec = cameras.get(site.camera_id)
            periods = list(clock_windows(plan, site, spec)) if spec else []
            item["clock_windows"] = [w.evidence() for w in periods]
            calibrated = not issues and bool(spec)
            usable = {s for s in starts if any(w.start <= s < w.end and w.valid for w in periods)}
            spans, quality, incomplete = _video(home, config, site, spec, set(starts), periods, files, streams,
                                                issues, plan.mapping.video_classes)
            blocked |= incomplete
            unresolved = sum(
                quality[k]
                for k in (
                    "pending_entries",
                    "unmatched_entries",
                    "unmatched_exits",
                    "unmapped_routes",
                    "wrong_direction",
                )
            )
            if quality["uncertain_quarters"]:
                issues.append(
                    f"{quality['uncertain_quarters']} movements near a time boundary require verification."
                )
            if unresolved:
                issues.append(f"{unresolved} unmatched or invalid gate observations.")
            item.update(unresolved=unresolved, calibrated=calibrated, quality=dict(quality))
            if spec:
                item["clock_offset_ms"] = spec.clock_offset_ms
                item["sync_uncertainty_ms"] = spec.sync_uncertainty_ms
            for start in starts:
                state = coverage(spans[start])
                if state == "complete" and start not in usable:
                    state = "partial"
                item[state] += 1
                if streams:
                    for (origin, destination), movement in routes(spec).items():
                        intervals.append(
                            dict(
                                kind=site.kind,
                                location_id=site.id,
                                start_local=start.isoformat(),
                                movement=movement,
                                origin=origin,
                                destination=destination,
                                coverage=state,
                            )
                        )
        rows.append(item)
    messages = []
    submission = checklist(plan, rows)
    video_checks(plan, submission["blockers"])
    messages.extend(msg for key, msg in submission["blockers"].items() if key.startswith("ttm_"))
    if plan.pilot_start:
        messages.append("Simulation only. Pilot coverage is outside the submission schedule.")
    elif not plan.full_scope:
        messages.append("Partial site register.")
    if errors:
        messages.append(errors[0])
    if tube:
        messages.append(f"{len(tube)} tube direction intervals outside the plan.")
    codes_checked = bool(plan.mapping.tube_classes and not plan.pilot_start
                         and observed == in_scope_codes == set(plan.mapping.tube_classes))
    if not plan.mapping.approval_reference:
        messages.append("Class mapping is provisional.")
    elif not codes_checked and any(s.kind == "ATC" for s in plan.sites):
        messages.append("Check mapped counter codes against in-scope observations, including explicit zeros.")
    if enabled:
        messages.append("Disarm the survey schedule before exporting.")
    if capturing:
        messages.append("Wait for the active camera shifts to close before exporting.")
    if blocked:
        messages.append("Finish analysis and verify the site configuration before export.")
    ready = bool(not plan.problems(config, include_clock=False) and ready_windows(plan, config, now.timestamp()))
    if ready and any(w["valid"] is False for site in rows for w in site.get("clock_windows", [])):
        messages.append("Recording can run only through consecutive calibrated windows. Recheck clocks before re-arming.")
    report = dict(
        configured=True,
        clock_checks=[c.model_dump() for c in plan.clock_checks],
        name=plan.name,
        project_id=plan.project_id,
        status="Pilot" if plan.pilot_start else "Provisional",
        message=" ".join(messages),
        service_online=service_online,
        schedule_ready=ready,
        scheduler_enabled=enabled,
        can_export=not blocked and not capturing and not enabled,
        # Legacy clients must never interpret source-code membership as ITC verification.
        mapping_verified=False,
        classification_scheme="Detailed" if "CAR" in plan.mapping.video_classes else "Legacy",
        video_classes=plan.mapping.video_classes,
        counter_classes=plan.mapping.tube_classes,
        count_checks=len(plan.itc.count_checks),
        field_logs=len(plan.itc.field_logs),
        excluded_quarters=len(excluded),
        mapping_reference_entered=bool(plan.mapping.approval_reference),
        mapping_observations_checked=codes_checked,
        submission=submission,
        sites=rows,
        tube_classes=sorted(required),
        windows=[dict(start=a.isoformat(), end=b.isoformat()) for a, b in sorted(windows)],
    )
    return report, intervals


def _version(home, plan):
    # Reviews are append-only. Capture progress changes the segment counts and states.
    # Do not hold a catalog read transaction while compressing a multi-hour handover.
    with review._reviews(home) as db:
        revision = db.execute("SELECT max(rowid) FROM decisions").fetchone()[0] if db else None
    segments = []
    if (home / "field.sqlite3").is_file():
        with FieldStore(home).db() as db:
            for site in plan.sites:
                if site.camera_id:
                    review._check_idle(db, site.camera_id)
                    segments.extend(
                        tuple(row)
                        for row in db.execute(
                            "SELECT camera,state,max(id),count(*) FROM segments WHERE camera=? GROUP BY state ORDER BY state",
                            (site.camera_id,),
                        )
                    )
    return revision, segments, atc_status(plan.storage(home))


class _LimitedScratch:
    """All append-only NDJSON streams share one budget, including the event buffer."""

    def __init__(self, file, budget):
        self.file = file
        self.budget = budget

    def __getattr__(self, name):
        return getattr(self.file, name)

    def __iter__(self):
        return iter(self.file)

    def write(self, data):
        if len(data) > self.budget[0]:
            raise review.NotReady("Survey work files exceed the indexed export allowance.")
        self.budget[0] -= len(data)
        return self.file.write(data)


@protected_export
def package(home, media=False, *, index=False):
    if media and index:
        raise review.NotReady("Choose either the video index or the full video ZIP.")
    review.check_transfer_idle(home)
    plan, config = load_plan(home)
    files = {} if media else None
    with ExitStack() as stack:
        budget = [INDEX_ZIP_LIMIT]

        def limited(file):
            return _LimitedScratch(file, budget) if index else file

        streams = {
            k: limited(stack.enter_context(tempfile.TemporaryFile(dir=home)))
            for k in ("segments", "events", "gates", "reviews")
        }
        before = _version(home, plan)
        with tempfile.TemporaryFile(dir=home) as buffer:
            report, intervals = collect(
                home, plan, config, streams={**streams, "buffer": limited(buffer)}, files=files
            )
        if not report["can_export"]:
            raise review.NotReady("Verify camera settings and complete analysis before export.")
        video_index = None
        if index:
            if not config or not streams["segments"].tell():
                raise review.NotReady("No analyzed recordings in these survey windows. Choose reports only.")
            root = config.archive_root(home)
            streams["segments"].seek(0)
            video_index, stamps = hsr_video_index.scan(streams["segments"], root)
        for stream in streams.values():
            stream.seek(0)
        extras = {k + ".ndjson": v for k, v in streams.items() if k != "events"}
        extras.update(
            {
                "plan.json": json_bytes(plan.model_dump(mode="json")),
                "coverage.json": json_bytes(report),
                "calibration.json": json_bytes(
                    {
                        s.camera_id: survey_settings(s.model_dump())
                        for s in config.cameras
                        if any(site.camera_id == s.camera_id for site in plan.sites)
                    }
                    if config
                    else {}
                ),
            }
        )
        raw = {name: path for name, (path, _) in (files or {}).items()}
        output = build_package(
            plan.storage(home),
            project_id=plan.project_id,
            intervals=intervals,
            events=(json.loads(line) for line in streams["events"]),
            settings=plan.mapping.model_dump(),
            plan=plan,
            od_sites=report["sites"],
            od_review=plan.od_review,
            raw_files=raw,
            video_index=video_index,
            extras=extras,
            reserve_gib=config.reserve_gib if config else 10,
        )
        try:
            if before != _version(home, plan) or (plan, config) != load_plan(home):
                raise review.NotReady("Project changed during export. Regenerate the package.")
            if index:
                hsr_video_index.recheck(root, stamps)
            if files:
                with ZipFile(output) as z:
                    inventory = {f["path"]: f["sha256"] for f in json.loads(z.read("manifest.json"))["files"]}
                    if any(inventory["raw/video/" + name] != sha for name, (_, sha) in files.items()):
                        raise review.NotReady("A recording failed its source checksum.")
            output.seek(0)
            return output
        except BaseException:
            output.close()
            raise
