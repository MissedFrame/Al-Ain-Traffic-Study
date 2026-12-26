"""Cross-shift HSR review from verified, explicitly selected frozen recounts."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
import re
from .hsr_itc_reports import PERIODS
from .hsr_project import DUBAI, QUARTER, quarter
from .tmc_itc import SITES, class_map, evidence_present, location_issue, point, SOURCE_FILES
from .tmc_source import digest


def _timeline(project, site_id):
    # Even a partial project must show missing junctions. Rehearsal dates are never eligible.
    days = [project.tmc_tuesday, project.tmc_tuesday + timedelta(days=1)]
    if site_id.startswith("F01"):
        days.extend(project.adr_weekend)
    for day in sorted(days):
        for _, h in PERIODS:
            t = datetime(day.year, day.month, day.day, h, tzinfo=DUBAI)
            for n in range(12):
                yield (t + n * QUARTER).isoformat()


def _field_evidence_gaps(project, assigned, expected):
    """List missing HSR field samples separately from frozen shift validation.

    CountCheck has already validated the class columns and scheduled site.
    This measures presence only. The shift checks reconcile the figures.
    """
    sampled = {
        r.location_id
        for r in project.itc.count_checks
        if not project.pilot_start
        and r.start_local.isoformat() in expected.get(r.location_id, ())
        and evidence_present(r.reviewer)
        and evidence_present(r.reference)
        and evidence_present(r.movement)
    }
    return [sid for sid in expected if sid in assigned and sid not in sampled]


def _complete_inventory(ctx):
    """A verified shift must still identify each recording and its session exactly once."""
    clips = ctx.get("clips") or []
    frames = Counter()
    hashes = set()
    for clip in clips:
        sid, sha = clip.get("session_id"), clip.get("sha")
        if (
            not sid
            or not isinstance(sha, str)
            or not re.fullmatch("[0-9a-f]{64}", sha)
            or sha in hashes
            or type(clip.get("frames")) is not int
            or clip["frames"] <= 0
            or clip.get("offset_frames", 0) != frames[sid]
            or type(clip.get("seq")) is not int
            or clip["seq"] < 0
            or clip.get("epoch") is None
        ):
            return False
        hashes.add(sha)
        frames[sid] += clip["frames"]
    return bool(clips) and list(frames) == ctx.get("sessions")


def _rows(doc, starts, mapping):
    """Return only scheduled classes reconciled against the sealed quarter summaries."""
    plan = doc["plan"]
    arms = {g["name"]: g["arm"] for g in plan["gates"]}
    routes = {r["id"] for r in plan["routes"]}
    sessions = set(doc["context"]["sessions"])
    summary = {q["start"]: q for q in doc["summary"]["quarters"]}
    observations = {
        (r["start_local"], r["origin"], r["destination"]): r["count"]
        for r in doc["itc"].get("od_observations", ())
        if not r["blind"]
    }
    counts = defaultdict(Counter)
    for e in doc["events"]:
        if e["decision"] == "reject":
            continue
        if (
            e["decision"] != "accept"
            or e.get("session_id") not in sessions
            or e.get("route_id") not in routes
            or e.get("vehicle_class") not in mapping
            or e["vehicle_class"] == "UNKNOWN"
        ):
            return None
        try:
            stamp = datetime.fromisoformat(e["exit_time"])
        except (KeyError, TypeError, ValueError):
            return None
        if stamp.tzinfo is None:
            return None
        time = quarter(stamp.astimezone(DUBAI)).isoformat()
        if time in starts:
            counts[time, e["route_id"]][mapping[e["vehicle_class"]]] += 1
    classes = sorted(set(mapping.values()))
    rows = []
    for stamp in sorted(starts):
        reported = summary.get(stamp)
        if not reported or reported["coverage"] != "complete":
            return None
        expected = Counter()
        for key, count in reported["classes"].items():
            if key not in mapping:
                return None
            expected[mapping[key]] += count
        actual = Counter()
        movements = []
        for r in plan["routes"]:
            c = counts[stamp, r["id"]]
            actual.update(c)
            independent = observations.get((stamp, r["origin"], r["destination"]))
            if plan["kind"] == "weaving" and independent != c.total():
                return None
            movements.append(
                dict(
                    route_id=r["id"],
                    origin=r["origin"],
                    destination=r["destination"],
                    approach=arms[r["origin"]],
                    departure=arms[r["destination"]],
                    turn=r["turn"],
                    total=c.total(),
                    independent=independent,
                    classes={k: c[k] for k in classes},
                )
            )
        if actual.total() != reported["total"] or actual != expected:
            return None
        rows.append((stamp, movements))
    return rows


def rollup(project, docs):
    """Input is the verified local ledger stream, never caller-supplied JSON."""
    assigned = {s.id: s for s in project.sites if s.camera_id}
    expected = {sid: list(_timeline(project, sid)) for sid in SITES}
    mapping = class_map(project)
    deliveries = []
    blockers = []
    covered = defaultdict(list)
    clips = defaultdict(set)
    layouts = defaultdict(set)
    if set(assigned) != set(SITES) or project.pilot_start:
        blockers.append("The campaign needs six ordinary junctions and two weaving sites outside simulation.")
    for doc in docs:
        ctx, itc = doc["context"], doc["itc"]
        sid = ctx.get("site")
        site = assigned.get(sid)
        job = doc["job_id"]
        starts = set(itc["eligible_starts"])
        deliveries.append(
            dict(
                job_id=job,
                revision=doc["revision"],
                frozen_digest=doc["frozen_digest"],
                site=sid,
                shift=ctx["shift_id"],
                camera_id=ctx["camera_id"],
                source_id=ctx.get("source_id"),
                reference=(itc["site"] or {}).get("reference"),
                recording_count=len(ctx.get("clips") or []),
                status=itc["status"],
            )
        )
        if (
            not site
            or sid not in expected
            or project.pilot_start
            or any(c["key"] == "project" and not c["ok"] for c in itc["checks"])
            or site.camera_id != ctx["camera_id"]
            or doc["plan"]["kind"] != SITES[sid]["kind"]
            or itc["project_id"] != project.project_id
            or not itc["site"]
            or itc["site"]["id"] != sid
            or itc["site"]["reference"] != point(site)["reference"]
            or doc["status"] != "frozen"
            or not doc["frozen_digest"]
            or not starts
            or not starts.issubset(expected[sid])
            or location_issue(project, site)
        ):
            blockers.append(f"{job} is held or belongs to another survey.")
            continue
        for clip in ctx.get("clips") or []:
            if clip.get("sha"):
                clips[clip["sha"]].add(job)
        # A correctly located, time-eligible draft still claims its quarters
        # when review is held. Never let a second claim hide that conflict.
        if itc["status"] != "review" or not mapping or itc["mapping"] != mapping:
            blockers.append(f"{job} has outstanding review or vehicle class checks.")
            rows = None
        elif not _complete_inventory(ctx):
            blockers.append(f"{job} has an incomplete or repeated recording inventory.")
            rows = None
        else:
            rows = _rows(doc, starts, mapping)
            if not rows:
                blockers.append(
                    f"{job} does not reconcile with its sealed quarterly totals, classes or OD evidence."
                )
        if not rows:
            for stamp in starts:
                covered[sid, stamp].append((job, None))
            continue
        layouts[sid].add(
            digest({k: v for k, v in doc["plan"].items() if k not in {"clock_offset_ms", "clock_verified"}})
        )
        for stamp, movements in rows:
            covered[sid, stamp].append((job, movements))
    reused = {j for jobs in clips.values() if len(jobs) > 1 for j in jobs}
    if reused:
        blockers.append("The same recorded clip was selected in multiple drafts.")
    result = []
    for sid, stamps in expected.items():
        site = assigned.get(sid)
        slots = []
        if len(layouts[sid]) > 1:
            blockers.append(f"{sid} has inconsistent gate plans.")
        for stamp in stamps:
            matches = covered[sid, stamp]
            row = dict(start=stamp, coverage="missing", job_id=None, total=None, movements=[])
            if len(matches) > 1:
                row.update(coverage="duplicate", competing_drafts=sorted(job for job, _ in matches))
            elif matches:
                job, values = matches[0]
                if values is None or job in reused or len(layouts[sid]) != 1:
                    row.update(coverage="held", job_id=job)
                else:
                    row.update(
                        coverage="complete",
                        job_id=job,
                        movements=values,
                        total=sum(m["total"] for m in values),
                    )
            slots.append(row)
        result.append(
            dict(
                site=point(site) or dict(SITES[sid], confirmed=False),
                camera_id=site.camera_id if site else None,
                latitude=site.latitude if site else None,
                longitude=site.longitude if site else None,
                location_issue=location_issue(project, site),
                expected_quarters=len(slots),
                covered_quarters=sum(s["coverage"] == "complete" for s in slots),
                quarters=slots,
            )
        )
    n = sum(s["expected_quarters"] for s in result)
    done = sum(s["covered_quarters"] for s in result)
    repeated = sum(q["coverage"] == "duplicate" for s in result for q in s["quarters"])
    if n != done:
        blockers.append(f"{n - done} scheduled site quarters lack a unique reviewed return.")
    return dict(
        status="held" if blockers else "review",
        certified=False,
        project_id=project.project_id,
        expected_quarters=n,
        covered_quarters=done,
        duplicate_quarters=repeated,
        field_evidence_gaps=_field_evidence_gaps(project, assigned, expected),
        blockers=blockers,
        sites=result,
        drafts=deliveries,
        source_files=SOURCE_FILES,
    )
