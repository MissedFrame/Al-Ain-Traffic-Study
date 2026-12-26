"""Live HSR checks for a desktop recount. Coverage, review and acceptance are distinct."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta

from study_classification.itc import DETAILED_CLASSES

from .field_movements import example_geometry, field_routes, survey_settings
from .hsr_itc_evidence import requirements
from .hsr_project import DUBAI, QUARTER, clock_windows, load_plan, quarter
from .tmc_engine import validate_plan
from .tmc_source import digest

# Traffic counts for TTM.xlsx, Sheet1!A3:F10. Local figure numbers repeat.
# F02 is a spatial hypothesis only. F09 follows column F despite the drawing conflict.
# Never import these projected points as decimal latitude or longitude.
_ROWS = (
    ("F01-TMC-1", 1, "1A1", "ADR Reem Island Station", 236068.94, 2712031.27),
    ("F01-TMC-2", 2, "1A1", "ADR Reem Island Station", 236017.76, 2712373.43),
    ("F02-TMC-2", 3, "1A1", "1A1 Jubail Island Area", 244917.60, 2716161.45),
    ("F02-TMC-1", 4, "1A1", "1A1 Jubail Island Area", 245565.73, 2715267.56),
    ("F04-TMC-1", 5, "1B1", "1B1 Al Reef Palace Area", 264867.41, 2707645.48),
    ("F06-TMC-1", 6, "1B1", "Al Reef Shooting Club Area", 272060.92, 2719610.75),
    (
        "F09-TMC-1",
        7,
        "1B3",
        "1B3 Area: TMC 1 should cover the weaving segments with clear OD traffic distribution",
        298924.02,
        2750350.43,
    ),
    (
        "F09-TMC-2",
        8,
        "1B3",
        "1B3 Area: TMC 2 should cover the weaving segments with clear OD traffic distribution",
        298946.48,
        2750392.60,
    ),
)
SITES = {
    key: {
        "id": key,
        "reference": f"TMC-{n}",
        "section": section,
        "area": area,
        "easting": east,
        "northing": north,
        "kind": "weaving" if n >= 7 else "turning",
    }
    for key, n, section, area, east, north in _ROWS
}
SOURCE_FILES = {
    "Traffic Survey Counts - HSR Scope.docx": "5aac39fb8e1b301257e6d97225bfc1ac30366ae0c6584ca2ed10f1fe05bacc3b",
    "Traffic counts for TTM.xlsx": "ab3d58660f01a28172cbb05bcca62d63518f2ae6500d7c55b30b030f909057e5",
}


def evidence_present(value):
    """Reject empty and placeholder declarations without judging the underlying approval."""
    if not isinstance(value, str):
        return False
    text = "".join(ch for ch in value.casefold() if ch.isalnum())
    return text not in {
        "",
        "0",
        "na",
        "none",
        "null",
        "tbd",
        "tbc",
        "todo",
        "unknown",
        "missing",
        "pending",
        "placeholder",
        "notapplicable",
        "notavailable",
        "notprovided",
        "notconfirmed",
        "unconfirmed",
        "tobeconfirmed",
        "tobedetermined",
        "pendingapproval",
    }


def point(site):
    if not site or site.id not in SITES:
        return None
    proposed = SITES[site.id]
    attested = site.tmc_point
    # Allow a documented disambiguation within a figure, never a cross-site substitution.
    row = next(
        (
            r
            for key, r in SITES.items()
            if key[:3] == site.id[:3] and attested and r["reference"] == attested.reference
        ),
        None,
    )
    confirmed = bool(row and evidence_present(attested.crs) and evidence_present(attested.confirmation))
    return dict(
        row or proposed,
        id=site.id,
        confirmed=confirmed,
        crs=attested.crs if confirmed else None,
        confirmation=attested.confirmation if confirmed else None,
    )


def dates(project, site):
    if not project or not site or project.pilot_start:
        return []
    return sorted({a.date().isoformat() for a, _ in project.windows(site)})


def location_issue(project, site):
    if not site or site.id not in SITES:
        return "Select the HSR site assigned to this recording."
    info = point(site)

    # The register identifies eight distinct video points. A tube counter may
    # legitimately share a video location and is outside this comparison.
    def distinct_point(s):
        coords = s.latitude, s.longitude
        return (
            None not in coords
            and coords != (0, 0)
            and not any(
                other.id != s.id and other.id in SITES and (other.latitude, other.longitude) == coords
                for other in project.sites
            )
        )

    if site.id.startswith(("F02", "F09")):
        pair = [s for s in project.sites if s.id[:3] == site.id[:3] and s.camera_id]
        if (
            len(pair) != 2
            or not all(
                point(s)
                and point(s)["confirmed"]
                and distinct_point(s)
                and s.kind == ("OD" if site.id.startswith("F09") else "TMC")
                for s in pair
            )
            or len({s.tmc_point.crs.casefold() for s in pair}) != 1
            or len({s.tmc_point.reference for s in pair}) != 2
        ):
            return (
                "Jubail map labels are absent from the register. Confirm both camera locations."
                if site.id.startswith("F02")
                else "E311/E75 map order and coordinate order differ. Confirm both carriageways and OD directions."
            )
    if not info["confirmed"] or not distinct_point(site):
        return "Record the surveyor-confirmed TTM reference, CRS, coordinates and location evidence."
    if (site.kind, info["kind"]) not in (("OD", "weaving"), ("TMC", "turning")):
        return "Check the survey method against the location register."
    return ""


def register_issues(project):
    if project.pilot_start:
        return {}
    return {
        "ttm_" + s.id: f"{s.id} · {issue}"
        for s in project.sites
        if s.id in SITES and (issue := location_issue(project, s))
    }


def _load(home, camera):
    try:
        project, config = load_plan(home)
        site = next((s for s in project.sites if s.camera_id == camera), None)
        spec = next((c for c in config.cameras if c.camera_id == camera), None) if config else None
        return project, site, spec
    except (ValueError, OSError, RuntimeError, OverflowError):
        return None, None, None


def metadata(home, camera):
    project, site, _ = _load(home, camera)
    return {
        "site": point(site),
        "dates": dates(project, site),
        "project_id": project.project_id if project else None,
        "gate_arms": site.tmc_point.gate_arms if site and site.tmc_point else {},
    }


def class_map(project):
    if not project or not evidence_present(project.mapping.approval_reference):
        return {}
    m = project.mapping.video_classes
    if (
        set(m) != set(DETAILED_CLASSES)
        or m.get("UNKNOWN") != "UNKNOWN"
        or any(v.strip() != v for v in m.values())
        or any(v.upper() == "UNKNOWN" and k != "UNKNOWN" for k, v in m.items())
        or any(not evidence_present(v) for k, v in m.items() if k != "UNKNOWN")
        or len({v.casefold() for v in m.values()}) < 3
        or (any(k != v for k, v in m.items()) and not evidence_present(project.itc.variation_reference))
    ):
        return {}
    return dict(m)


def recorded_plan(movement):
    """Expand the field-only all-pairs option before validating the detached desktop plan."""
    return validate_plan(dict(movement, routes=field_routes(movement)))


def _layout(plan, spec, site=None):
    if not spec or not spec.calibration_id or not spec.movement or plan.get("perspective"):
        return False
    try:
        expected = recorded_plan(spec.movement)

        def lines(layout):
            return {frozenset((tuple(g["line"][:2]), tuple(g["line"][2:]))) for g in layout["gates"]}

        if lines(expected) == lines(example_geometry("OD" if expected["kind"] == "weaving" else "TMC")):
            return False
    except (TypeError, ValueError, KeyError):
        return False

    # Compare using named gates, not sketch order. Preserve the field route identifiers.
    def layout(x):
        return (
            x["kind"],
            x["max_travel_seconds"],
            {g["name"]: (g["line"], g["enter_direction"], g["role"]) for g in x["gates"]},
            {r["id"]: (r["origin"], r["destination"], r["turn"], r["blind"]) for r in x["routes"]},
        )

    arms = site.tmc_point.gate_arms if site and site.tmc_point else {}
    return (
        layout(expected) == layout(plan)
        and set(arms) <= {g["name"] for g in plan["gates"]}
        and all(g["arm"] == arms.get(g["name"], g["name"]) for g in plan["gates"])
    )


def _time(value):
    return datetime.fromisoformat(value).astimezone(DUBAI)


def _signals(project, site, spec, doc, events, src):
    """Match only whole, calibrated quarters. Suppress both sides of an uncertain boundary."""
    ctx, plan = doc["context"], doc["plan"]
    q = {q["start"] for q in doc["summary"]["quarters"] if q["coverage"] == "complete"}
    scheduled = set()
    eligible = set()
    windows = []
    uncertain = set()
    clocks_ok = False
    if not site or not spec or not project or project.pilot_start or not ctx.get("clock_verified"):
        return scheduled, eligible, windows, uncertain, clocks_ok
    start, end = _time(ctx["start"]), _time(ctx["end"])
    try:
        checks = list(clock_windows(project, site, spec))
    except (ValueError, OverflowError):
        return scheduled, eligible, windows, uncertain, False
    for w in checks:
        if w.end <= start or w.start >= end:
            continue
        windows.append(w)
        period = {w.start + i * QUARTER for i in range(12)}
        scheduled.update(t.isoformat() for t in period)
        if not (
            w.valid
            and plan["clock_offset_ms"] == w.offset_ms
            and (src is None or src.scheduled_clock is None or src.scheduled_clock == w.evidence())
        ):
            continue
        clocks_ok = True
        margin = timedelta(milliseconds=w.uncertainty_ms)
        for event in events:
            if event.get("decision") == "reject" or (
                event.get("kind") != "movement" and event.get("decision") != "accept"
            ):
                continue
            if not event.get("exit_time"):
                return scheduled, set(), windows, uncertain, False
            t = _time(event["exit_time"])
            lo, hi = quarter(t - margin), quarter(t + margin)
            if lo != hi:
                uncertain.update({lo, hi} & period)
        eligible.update(t.isoformat() for t in period if t.isoformat() in q and t not in uncertain)
    excluded = {o.start_local.isoformat() for o in project.itc.outages if o.location_id == site.id}
    return scheduled, eligible - excluded, windows, uncertain, clocks_ok


def _od_issue(project, site, plan, starts, events):
    """Reconcile directed gate pairs first, before combining parallel lanes into arms."""
    if plan.get("kind") != "weaving":
        return "Choose the weaving layout for this site."
    gates = {g["name"]: g for g in plan["gates"]}
    pairs = {}
    exits = defaultdict(set)
    arms = {}
    for gate in gates.values():
        label = gate["arm"]
        key = " ".join(label.casefold().split())
        if arms.setdefault(key, label) != label:
            return f"Use one spelling for the same road arm. Check {arms[key]} and {label}."
    for route in plan["routes"]:
        a, b = route["origin"], route["destination"]
        if route.get("blind"):
            return f"Route {a} to {b} is blind. Check coverage before computing the split."
        if a == b or gates[a]["role"] == "exit" or gates[b]["role"] == "entry":
            return f"Check the entry and exit directions on {a} to {b}."
        pairs[route["id"]] = a, b
        exits[gates[a]["arm"]].add(gates[b]["arm"])
    unused = gates.keys() - {name for pair in pairs.values() for name in pair}
    if unused:
        return f"Check weaving gates without a route. Review {', '.join(sorted(unused))}."
    if len(exits) < 2 or any(len(v) < 2 for v in exits.values()):
        return "Check at least two origin arms and two distinct exit arms per origin."
    if not (project and site and starts and evidence_present(project.itc.od_reference)):
        return "Link the weaving site, verify coverage and provide independent OD evidence."
    allowed = set(pairs.values())
    refs = {}
    # An extra observation in this shift can expose a missed or reversed route.
    # Looking up planned keys alone could leave that disagreement invisible.
    for r in project.od_review:
        if r.location_id != site.id or r.start_local not in starts:
            continue
        key = (r.start_local, r.origin, r.destination)
        if (r.origin, r.destination) not in allowed:
            return f"Unmapped OD reference from {r.origin} to {r.destination} at {r.start_local}."
        if key in refs or r.blind:
            return f"Duplicated or blind OD reference from {r.origin} to {r.destination} at {r.start_local}."
        if not evidence_present(r.reference) or not evidence_present(r.reviewer):
            return (
                f"Record the OD reviewer and reference from {r.origin} to {r.destination} at {r.start_local}."
            )
        refs[key] = r.count
    counts = Counter()
    for e in events:
        if e["decision"] != "accept":
            continue
        if not e.get("exit_time"):
            return "A reviewed journey has no timed exit."
        stamp = quarter(_time(e["exit_time"])).isoformat()
        if stamp not in starts:
            continue
        pair = pairs.get(e.get("route_id"))
        if pair != (e.get("origin"), e.get("destination")):
            return f"A reviewed route disagrees with its observed gates at {stamp}."
        counts[stamp, *pair] += 1
    for stamp in sorted(starts):
        for a, b in pairs.values():
            key = (stamp, a, b)
            if refs.get(key) is None:
                return f"Missing independent count from {a} to {b} at {stamp}. Include observed zeros."
            if refs[key] != counts[key]:
                return f"Check {a} to {b} at {stamp}. Reviewed {counts[key]}, independent {refs[key]}."
    return None


def _sample_ok(refs, plan, events, mapping, limits):
    """Honor every applicable independently supplied classified count, including zeros."""
    if not mapping or limits.max_total_difference is None or limits.max_class_difference is None:
        return False
    keys = {r["id"] + " " + r["turn"]: r["id"] for r in plan["routes"]}
    grouped = defaultdict(Counter)
    for e in events:
        if e["decision"] == "accept":
            key = quarter(_time(e["exit_time"])), e["route_id"]
            grouped[key][mapping.get(e["vehicle_class"], "UNKNOWN")] += 1
    for ref in refs:
        if ref.movement not in keys:
            return False
        counts = grouped[ref.start_local, keys[ref.movement]]
        if (
            counts["UNKNOWN"]
            or abs(counts.total() - sum(ref.counts.values())) > limits.max_total_difference
            or any(abs(counts[k] - value) > limits.max_class_difference for k, value in ref.counts.items())
        ):
            return False
    return True


def assessment(home, doc, events, src=None):
    """Evaluate against current project declarations without editing the sealed ledger."""
    ctx, plan, summary = doc["context"], doc["plan"], doc["summary"]
    project, site, spec = _load(home, ctx["camera_id"])
    info = point(site)
    days = dates(project, site)
    checks = []

    def check(key, label, ok, detail, passed="Checked"):
        checks.append({"key": key, "label": label, "ok": bool(ok), "detail": passed if ok else detail})
        return bool(ok)

    real = check(
        "project",
        "HSR campaign",
        project and not project.pilot_start and not (home / "run.json").exists(),
        "Select a field HSR campaign. Simulations and standalone files are for testing only.",
    )
    issue = location_issue(project, site)
    linked = check(
        "site",
        "TTM location",
        not issue and spec and spec.site == site.id and ctx.get("site") == site.id,
        issue or "Camera and archived site assignment must agree.",
        (info or {}).get("reference", ""),
    )
    cal = check(
        "calendar",
        "Survey dates",
        days
        and project.calendar_confirmed
        and evidence_present(project.itc.dates_reference)
        and (
            not site.id.startswith("F01")
            or not project.adr_weekend
            or evidence_present(project.weekend_reference)
        )
        and not set(days).intersection(day.isoformat() for day in project.holidays),
        "Confirm representative school-term dates, public holiday exclusions and agreed ADR extras.",
    )
    expected = 36 * len(days) if days else 72
    mapped = class_map(project)
    check(
        "mapping",
        "Vehicle code list",
        mapped,
        "Confirm the detailed video class crosswalk and any agreed variations.",
    )
    capture_ok = bool(src and spec and src.capture_settings == {digest(survey_settings(spec.model_dump()))})
    layout = check(
        "layout",
        "Recorded gate plan",
        info
        and plan["kind"] == info["kind"]
        and capture_ok
        and _layout(plan, spec, site)
        and not any(r.get("blind") for r in plan["routes"]),
        "Match the calibrated field plan, method, visible routes and recorded camera settings.",
    )
    starts, eligible, windows, uncertain, valid_clock = _signals(project, site, spec, doc, events, src)
    check(
        "clock",
        "Dubai clock",
        valid_clock and not uncertain,
        "Check the measured correction, recording clock and shift date."
        if not uncertain
        else f"Clock uncertainty touches {len(uncertain)} quarters. Reconcile crossings at their boundaries.",
    )
    # Timing-eligible rows are still draft until the remaining checks have been reconciled.
    if not (real and linked and cal and layout and ctx.get("continuous") and valid_clock):
        eligible.clear()
    coverage = check(
        "coverage",
        "Shift coverage",
        starts and starts == eligible,
        f"{len(eligible)} of {len(starts)} scheduled quarters covered in this shift. Check lead-in and gaps."
        if starts
        else "No verified scheduled window in this recording.",
        f"All {len(starts)} quarters in the overlapping survey windows are covered.",
    )
    review = check(
        "review",
        "Movement review",
        not summary["pending"] and not summary["exceptions"],
        f"{summary['pending']} pending movements and {summary['exceptions']} open exceptions.",
    )
    classified = check(
        "classes",
        "Class decisions",
        not summary["unknown"],
        f"{summary['unknown']} included journeys remain UNKNOWN. Review the vehicle evidence.",
    )
    missing = []
    samples_ok = True
    if project and site:
        missing = [
            name
            for name, value, _ in requirements(project)
            if (value is None or (isinstance(value, str) and not evidence_present(value)))
            and name not in {"counter_validation", "tube_mapping", "legacy_video"}
            and (name != "od_reference" or site.kind == "OD")
        ]
        logdays = {
            x.day
            for x in project.itc.field_logs
            if x.location_id == site.id and evidence_present(x.reference) and evidence_present(x.supervisor)
        }
        if not windows or any(w.start.date() not in logdays for w in windows):
            missing.append("daily_log")
        refs = [
            r
            for r in project.itc.count_checks
            if r.location_id == site.id and r.start_local.isoformat() in starts
        ]
        if refs:
            samples_ok = check(
                "samples",
                "Field count samples",
                review
                and starts == eligible
                and all(evidence_present(r.reference) and evidence_present(r.reviewer) for r in refs)
                and _sample_ok(refs, plan, events, mapped, project.itc),
                "Reconcile the recorded route and class totals against the agreed project limits.",
            )
    else:
        missing = ["project plan"]
    check("evidence", "Field records", not missing, "Missing or unverified · " + ", ".join(missing))
    score = doc.get("validation")
    compared = check(
        "validation",
        "Independent comparison",
        score
        and evidence_present(score.get("reference_sha256"))
        and score.get("bin_basis") == "Dubai exit"
        and score.get("reference") == score.get("matched") == score.get("predicted") == summary["total"]
        and all(
            score.get(k) == 0
            for k in (
                "quarter_shifts",
                "absolute_error",
                "missed",
                "extra",
                "ambiguous",
                "class_wrong",
                "class_unresolved",
                "possible_wrong_routes",
            )
        ),
        "Reconcile missed, extra, ambiguous, class and interval differences against complete independent observations.",
    )
    weaving = plan["kind"] == "weaving" or (info and info["kind"] == "weaving")
    if weaving:
        issue = _od_issue(project, site, plan, eligible, events)
        if not issue:
            if not coverage:
                issue = "Check all scheduled quarters in this shift before using OD shares."
            elif not review:
                issue = "Review every pending movement and exception before checking OD splits."
            elif not (classified and mapped and samples_ok):
                issue = "Resolve vehicle classes and reconcile the classified field counts."
            elif not compared:
                issue = "Check the independent journey comparison. Matching OD totals can hide swapped exits."
        check(
            "od",
            "Weaving distribution",
            not issue,
            issue,
            f"{len(eligible) * len(plan['routes'])} independent gate counts matched across "
            f"{len(eligible)} quarters.",
        )
    # Bind the relevant project declarations and the actual clock selected, allowing
    # unrelated site logs and later checks to be added without invalidating a shift.
    evidence = None
    if project and site:
        evidence = project.model_dump(mode="json", exclude={"sites", "clock_checks"})
        evidence["sites"] = [s.model_dump(mode="json") for s in project.sites if s.id[:3] == site.id[:3]]
        evidence["od_review"] = [
            r for r in evidence["od_review"] if r["location_id"] == site.id and r["start_local"] in starts
        ]
        for key in ("field_logs", "outages", "count_checks"):
            evidence["itc"][key] = [
                r
                for r in evidence["itc"][key]
                if r["location_id"] == site.id
                and (
                    r.get("day") in {w.start.date().isoformat() for w in windows}
                    or r.get("start_local") in starts
                )
            ]
    binding = digest([SOURCE_FILES, info, days, mapped, [w.evidence() for w in windows], evidence])
    sealed = ctx.get("itc_binding")
    check(
        "frozen",
        "Frozen revision",
        doc["status"] == "frozen" and sealed == binding,
        "Freeze this revision after review. A changed project or older seal needs a new draft.",
    )
    if sealed and binding != sealed:
        eligible.clear()
        for c in checks:
            if c["key"] in {"coverage", "od"} and c["ok"]:
                c.update(ok=False, detail="The frozen survey evidence changed. Recheck the shift.")
    # Keep the project evidence separate from the sealed events. Only expose
    # this site's linked shift, with no reviewer identities or off-shift records.
    comparison = {}
    if weaving:
        comparison["od_observations"] = [
            {k: r[k] for k in ("start_local", "origin", "destination", "count", "blind")}
            for r in (evidence or {}).get("od_review", ())
            if r["start_local"] in eligible
            and (r["blind"] or (evidence_present(r["reference"]) and evidence_present(r["reviewer"])))
        ]
    return dict(
        **comparison,
        status="review" if all(c["ok"] for c in checks) else "held",
        certified=False,
        site=info,
        project_id=project.project_id if project else None,
        dates=days,
        expected_quarters=expected,
        covered_quarters=len(eligible),
        eligible_starts=sorted(eligible),
        checks=checks,
        mapping=mapped,
        binding=binding,
        source_files=SOURCE_FILES,
    )
