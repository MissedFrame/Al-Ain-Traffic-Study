"""Versioned, draft-only classified reports for a retrospective TMC replay.

All exports and comparison runs share the same occurrence filter. Corrected
exit time owns the quarter. File, entry and inference timestamps do not.
"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from io import BytesIO
from itertools import islice
from types import SimpleNamespace

from study_classification.itc import DETAILED_CLASSES

from . import hsr_itc_graphics, tmc_validation
from .hsr_itc_reports import PERIODS
from .hsr_project import DUBAI, QUARTER, quarter

_LEDGER_ROWS = 1_048_575  # Excel reserves one row per sheet for the column names.


def _class_list(context):
    return list(dict.fromkeys([*(context.get("classes") or DETAILED_CLASSES), "UNKNOWN"]))


def _included(event):
    decision = event.get("decision", "pending")
    return decision == "accept" or (decision == "pending" and event["kind"] == "movement")


def _gate_evidence(report):
    """Direction-specific evidence for the full recording, including margins.

    Count an open marker only on the side it actually observed. A review link
    also carries the opposite end's evidence for convenience. Its companion
    row owns that marker. The two sides are never added to the journey total.
    """
    stats = defaultdict(Counter)
    for r in report.routes.values():
        for side, name in (("entry", r["origin"]), ("exit", r["destination"])):
            counts = stats[name, side]
            counts["routes"] += 1
            counts["blind"] += int(r.get("blind", False))
    for e in report.events:
        if _included(e):
            r = report.routes[e["route_id"]]
            for key in ((r["origin"], "entry"), (r["destination"], "exit")):
                counts = stats[key]
                counts["paired"] += 1
                counts["reviewed"] += int(e.get("decision") == "accept")
                counts["sensitive"] += int(bool(e.get("unstable")))
        elif e.get("decision", "pending") == "pending" and e["kind"] == "exception":
            if e.get("reason") in {"entry_without_exit", "expired"} and e.get("origin") in report.arms:
                stats[e["origin"], "entry"]["open"] += 1
            elif e.get("reason") == "ambiguous_lane_assignment":
                stats[e["origin"], "entry"]["open"] += 1
                stats[e["destination"], "exit"]["open"] += 1
            elif e.get("reason") == "exit_without_entry" and e.get("destination") in report.arms:
                stats[e["destination"], "exit"]["open"] += 1
    return [
        {
            "gate": name,
            "arm": report.arms[name],
            "side": side,
            "routes": c["routes"],
            "blind": c["blind"],
            "paired": c["paired"] if c["routes"] > c["blind"] else None,
            "reviewed": c["reviewed"] if c["routes"] > c["blind"] else None,
            "sensitive": c["sensitive"] if c["routes"] > c["blind"] else None,
            "open": c["open"],
        }
        for (name, side), c in sorted(stats.items())
    ]


def _counted(events, classes, routes):
    """Use immutable occurrence keys, independent of route descriptions and track labels."""
    seen = set()
    for event in events:
        if event["id"] in seen:
            raise ValueError("A TMC event occurs twice in this job.")
        seen.add(event["id"])
        if not _included(event):
            continue
        if (
            event.get("route_id") not in routes
            or type(event.get("entry_us")) is not int
            or type(event.get("exit_us")) is not int
            or not 0 <= event["entry_us"] < event["exit_us"]
        ):
            raise ValueError("Each counted movement requires an allowed route and two ordered crossings.")
        yield {
            "id": event["id"],
            "session_id": event["session_id"],
            "route_id": event["route_id"],
            "entry_us": event["entry_us"],
            "exit_us": event["exit_us"],
            "exit_time": event.get("exit_time"),
            "pending": event.get("decision", "pending") == "pending",
            "vehicle_class": event["vehicle_class"] if event.get("vehicle_class") in classes else "UNKNOWN",
        }


def score(plan, events, context, reference, tolerance_ms):
    """Compare the whole shift against a complete, independently reviewed journey list."""
    classes = _class_list(context)
    routes = [r["id"] for r in plan["routes"]]
    predictions = list(_counted(events, classes, set(routes)))
    return tmc_validation.evaluate(predictions, context, routes, classes, reference, tolerance_ms)


def _time(stamp):
    dt = datetime.fromisoformat(stamp)
    if dt.utcoffset() is None:
        raise ValueError("TMC source times require an explicit UTC offset.")
    return dt.astimezone(DUBAI)


class _Report:
    def __init__(self, plan, events, context):
        self.classes = _class_list(context)
        self.plan, self.events, self.context = plan, events, context
        self.routes = {r["id"]: r for r in plan["routes"]}
        if not self.routes or len(self.routes) != len(plan["routes"]):
            raise ValueError("Every TMC route needs a unique ID.")
        self.arms = {g["name"]: g.get("arm") or g["name"] for g in plan["gates"]}
        self.approaches = defaultdict(list)
        self.od = defaultdict(lambda: defaultdict(list))
        self.blind = set()
        for rid, route in self.routes.items():
            approach = self.arms[route["origin"]]
            self.approaches[approach].append(rid)
            self.od[approach][self.arms[route["destination"]]].append(rid)
            if route.get("blind"):
                self.blind.add(rid)
        self.trusted = bool(context.get("clock_verified"))
        self.start, self.end = _time(context["start"]), _time(context["end"])
        self.origin = quarter(self.start) if self.trusted else self.start
        # Require a full traversal's worth of lead-in before certifying the first interval.
        self.first_complete = self.start + timedelta(seconds=plan.get("max_travel_seconds", 120))
        self.n = (self.end - self.origin - timedelta(microseconds=1)) // QUARTER + 1
        if self.end <= self.start or self.n > 1_048_575 // (1 + len(self.routes) + len(self.approaches)):
            raise ValueError("Select a positive shift interval within the Excel row limit.")
        self.tally = defaultdict(Counter)
        self.bins = defaultdict(Counter)
        self.unreviewed = set()
        self.outside = 0
        session_clock = {sid: _time(t) for sid, t in (context.get("session_starts") or {}).items()}
        for e in _counted(events, self.classes, self.routes):
            self.tally[e["route_id"]][e["vehicle_class"]] += 1
            if e["exit_time"]:
                dt = _time(e["exit_time"])
            elif e["session_id"] in session_clock:
                dt = session_clock[e["session_id"]] + timedelta(microseconds=e["exit_us"])
            elif not self.trusted and len(context.get("sessions", [])) <= 1:
                dt = self.start + timedelta(microseconds=e["exit_us"])
            else:
                dt = None
            if not dt or not self.start <= dt < self.end:
                self.outside += 1
                continue
            index = (dt - self.origin) // QUARTER
            self.bins[index, e["route_id"]][e["vehicle_class"]] += 1
            if e["pending"] and plan.get("kind") == "weaving":
                self.unreviewed.add((index, self.arms[self.routes[e["route_id"]]["origin"]]))
        self.candidates = Counter()
        for counts in self.tally.values():
            self.candidates.update(counts)
        self.hours = range(-(self.origin.minute // 15) if self.trusted else 0, self.n, 4)
        self.peaks = list(self._peaks())

    def label(self, index):
        if not self.trusted:
            return f"+{index // 4:02}:{index % 4 * 15:02}:00"
        return (self.origin + index * QUARTER).isoformat()

    def coverage(self, index, width, ids):
        if not self.blind.isdisjoint(ids):
            return "blind"
        if not self.trusted:
            return "unverified"
        opening = self.origin + index * QUARTER
        if (
            not self.context.get("continuous")
            or self.outside
            or opening < self.first_complete
            or opening + width * QUARTER > self.end
        ):
            return "partial"
        return "complete"

    def interval(self, index, width, ids):
        status = self.coverage(index, width, ids)
        counts = Counter()
        for i in range(index, index + width):
            for rid in ids:
                values = self.bins.get((i, rid))
                if values:
                    counts.update(values)
        volume = counts.total()
        return {
            "start": self.label(index),
            "coverage": status,
            "candidates": volume,
            "total": volume if status == "complete" else None,
            "classes": dict(counts),
        }

    def _peaks(self):
        if not self.trusted:
            return
        day = self.origin.replace(hour=0, minute=0)
        while day < self.end:
            for label, hour in PERIODS:
                opening = day.replace(hour=hour)
                if opening >= self.end or opening + 12 * QUARTER <= self.start:
                    continue
                first = (opening - self.origin) // QUARTER
                status = self.coverage(first, 12, self.routes)
                start, total, idx = None, None, None
                if status == "complete":
                    # Select one common junction hour, with the earliest tied maximum.
                    idx = max(
                        range(first, first + 9), key=lambda i: self.interval(i, 4, self.routes)["total"]
                    )
                    start = self.label(idx)
                    total = self.interval(idx, 4, self.routes)["total"]
                yield (
                    idx,
                    {
                        "date": day.date().isoformat(),
                        "period": label,
                        "start": start,
                        "total": total,
                        "coverage": status,
                    },
                )
            day += timedelta(days=1)

    def _route_counts(self, rid):
        r = self.routes[rid]
        return {
            "route_id": rid,
            "origin": r["origin"],
            "destination": r["destination"],
            "turn": r["turn"],
            "approach": self.arms[r["origin"]],
            "departure": self.arms[r["destination"]],
            "total": self.tally[rid].total(),
            "classes": {c: self.tally[rid][c] for c in self.classes},
            "blind": rid in self.blind,
        }

    def result(self):
        warnings = []
        if self.context.get("evidence_note"):
            warnings.append(self.context["evidence_note"])
        if not self.trusted:
            warnings.append(
                "Clock unverified. Intervals use elapsed time. Dubai totals and peaks are withheld."
            )
        if not self.context.get("continuous"):
            warnings.append("Discontinuous source. Check footage and session boundaries before using totals.")
        if self.outside:
            warnings.append(f"{self.outside} candidates lack a valid shift timestamp. Check source timing.")
        if self.blind:
            warnings.append("Blind routes require independent coverage. A missing count is not zero.")
        pending = sum(
            e["kind"] == "movement" and e.get("decision", "pending") == "pending" for e in self.events
        )
        unresolved = sum(
            e["kind"] == "exception" and e.get("decision", "pending") == "pending" for e in self.events
        )
        if pending or unresolved:
            warnings.append(
                f"Draft includes {pending} pending movements and excludes {unresolved} open exceptions."
            )
        if self.candidates["UNKNOWN"]:
            warnings.append("Unresolved vehicle classes are retained as UNKNOWN.")
        evidence = {}
        if self.plan.get("kind") == "weaving":
            evidence["weaving_gates"] = _gate_evidence(self)
            warnings.append("Independent origin and exit checks are required for the HSR weaving return.")
            if len(self.od) < 2:
                warnings.append("Map at least two distinct origin arms to assess a weaving segment.")
            if any(len(exits) < 2 for exits in self.od.values()):
                warnings.append("A single exit cannot establish a weaving split. Its share is withheld.")
            if unresolved:
                warnings.append("Open gate exceptions prevent a reliable weaving split. Shares are withheld.")
        q = [self.interval(i, 1, self.routes) for i in range(self.n)]
        h = [self.interval(i, 4, self.routes) for i in self.hours]
        peaks = [p for _, p in self.peaks]
        eligible = [p for p in peaks if p["total"] is not None]
        if self.trusted and (not peaks or len(eligible) < len(peaks)):
            warnings.append(
                "A peak requires all twelve scheduled quarters on every route and lead-in footage."
            )
        states = {row["coverage"] for row in q}
        return dict(
            **evidence,
            counts=[self._route_counts(rid) for rid in self.routes],
            coverage=next(iter(states)) if len(states) == 1 else "partial",
            total=self.candidates.total(),
            unknown=self.candidates["UNKNOWN"],
            pending=pending,
            exceptions=unresolved,
            rejected=sum(e.get("decision") == "reject" for e in self.events),
            peak=max(eligible, key=lambda p: p["total"], default=None),
            peaks=peaks,
            quarters=q,
            hours=h,
            warnings=warnings,
        )

    def groups(self):
        yield ["Junction", None, None, None, None], self.routes
        for arm, ids in self.approaches.items():
            yield ["Approach", arm, None, None, None], ids
        for rid, route in self.routes.items():
            yield (
                ["Movement", self.arms[route["origin"]], rid, route["turn"], self.arms[route["destination"]]],
                [rid],
            )

    def interval_rows(self, indices, width):
        for index in indices:
            for group, ids in self.groups():
                tally = self.interval(index, width, ids)
                visible = tally["coverage"] == "complete"
                yield [
                    tally["start"],
                    *group,
                    tally["coverage"],
                    tally["candidates"] if tally["coverage"] != "blind" else None,
                    tally["total"],
                    *(tally["classes"].get(c, 0) if visible else None for c in self.classes),
                ]

    def peak_rows(self):
        for index, peak in self.peaks:
            if index is None:
                yield [
                    peak["date"],
                    peak["period"],
                    None,
                    "Junction",
                    None,
                    None,
                    None,
                    None,
                    peak["coverage"],
                ]
            else:
                for row in self.interval_rows([index], 4):
                    yield [peak["date"], peak["period"], *row]


def summary(plan, events, context):
    """Return provisional counts plus separately coverage-qualified interval totals."""
    return _Report(plan, events, context).result()


class _Scope:
    """An export-time view of one recorded shift against the current HSR schedule.

    Keep analysis margins, off-period evidence and other days in the raw sheets.
    A scheduled cell needs both a project match and independent recording coverage.
    """

    def __init__(self, report, itc):
        self.report = report
        self.itc = itc
        self.site = itc.get("site") or {}
        self.confirmed = all(self.site.get(k) for k in ("confirmed", "crs", "confirmation"))
        self.status = itc.get("status", "held") if self.confirmed else "held"
        self.eligible = {_time(stamp) for stamp in itc.get("eligible_starts", ())}
        self.origin = quarter(report.start)
        self.periods = []
        dates = itc.get("dates", ()) if self.site else ()
        for date in sorted(set(dates)):
            day = datetime.fromisoformat(date).replace(tzinfo=DUBAI)
            for period, hour in PERIODS:
                opening = day.replace(hour=hour)
                first = (opening - self.origin) // QUARTER
                self.periods.append((date, period, first))
        self.scheduled = {idx for _, _, first in self.periods for idx in range(first, first + 12)}
        mapping = itc.get("mapping") or {}
        valid = (
            set(mapping) == set(report.classes) == set(DETAILED_CLASSES)
            and mapping.get("UNKNOWN") == "UNKNOWN"
            and all(isinstance(v, str) and v.strip() for v in mapping.values())
            and all(v.upper() != "UNKNOWN" for k, v in mapping.items() if k != "UNKNOWN")
            and len({v.casefold() for v in mapping.values()}) >= 3
        )
        self.mapping = mapping if valid else {}
        self.labels = sorted(set(self.mapping.values()) - {"UNKNOWN"}) + ["UNKNOWN"] if valid else []

    def checks(self):
        yield ["scope", "Project status", self.status, self.itc.get("project_id")]
        yield [
            "source",
            "Schedule",
            "reference",
            "Traffic Survey Counts - HSR Scope, Table 1 and TMC requirements",
        ]
        yield ["register", "Site register", "reference", "Traffic counts for TTM, Sheet1!A3:F10"]
        for name, value in self.itc.get("source_files", {}).items():
            yield ["source", name, "SHA-256", value]
        if self.itc.get("binding"):
            yield ["project", "Recount binding", "SHA-256", self.itc["binding"]]
        if self.site:
            for key in ("reference", "id", "section", "area", "kind", "easting", "northing"):
                yield ["site", key, "recorded" if self.confirmed else "provisional", self.site.get(key)]
            if self.confirmed:
                yield ["coordinates", "Coordinate system", "declared", self.site["crs"]]
                yield ["coordinates", "Location evidence", "declared", self.site["confirmation"]]
            else:
                yield [
                    "coordinates",
                    "Coordinate system",
                    "unverified",
                    "Provisional site assignment. The source has no verified CRS. Confirm the point and system before conversion.",
                ]
            yield ["dates", "Expected Dubai dates", "planned", ", ".join(sorted(self.itc.get("dates", ())))]
            for k in ("expected_quarters", "covered_quarters"):
                yield ["quarters", k, "shift", self.itc.get(k)]
        else:
            yield [
                "site",
                "Site assignment",
                "held",
                "No linked HSR site. No survey cells can be attributed.",
            ]
        for item in self.itc.get("checks", ()):
            yield [item["key"], item["label"], "pass" if item["ok"] else "held", item["detail"]]
        if self.mapping:
            for code in self.report.classes:
                yield ["class", code, "mapped", self.mapping[code]]
        else:
            yield [
                "class",
                "Video class mapping",
                "held",
                "A complete agreed mapping is required for HSR totals.",
            ]

    def coverage(self, index, width):
        if not self.site:
            return "unlinked"
        if not self.confirmed:
            return "provisional"
        if self.site.get("kind") != self.report.plan.get("kind"):
            return "site mismatch"
        opening = self.origin + index * QUARTER
        if self.report.trusted and (
            opening >= self.report.end or opening + width * QUARTER <= self.report.start
        ):
            return "missing"
        state = self.report.coverage(index, width, self.report.routes)
        if state != "complete":
            return state
        if not self.mapping:
            return "unmapped"
        if not all(
            i in self.scheduled and self.origin + i * QUARTER in self.eligible
            for i in range(index, index + width)
        ):
            return "held"
        return "complete"

    def windows(self, mode):
        for date, period, first in self.periods:
            if mode == "peak":
                state = self.coverage(first, 12)
                best = None
                if state == "complete":
                    best = max(
                        range(first, first + 9),
                        key=lambda i: self.report.interval(i, 4, self.report.routes)["total"],
                    )
                yield date, period, best, 4, state
            else:
                width = 4 if mode == "hourly" else 1
                for i in range(first, first + 12, width):
                    yield date, period, i, width, self.coverage(i, width)

    def rows(self, mode):
        for date, period, i, width, state in self.windows(mode):
            # A held shift can have an elapsed clock. Use the scheduled local
            # labels even then, with no inferred link between footage and site.
            start = (self.origin + i * QUARTER).isoformat() if i is not None else None
            for group, ids in self.report.groups():
                prefix = [
                    self.site["reference"],
                    self.site["id"],
                    self.status,
                    date,
                    period,
                    start,
                    *group,
                    state,
                ]
                if state != "complete":
                    yield [*prefix, None, *([None] * len(self.labels))]
                    continue
                tally = self.report.interval(i, width, ids)
                yield [*prefix, tally["total"], *self.class_counts(tally)]

    def class_counts(self, tally):
        counts = Counter()
        for code, n in tally["classes"].items():
            counts[self.mapping[code]] += n
        return [counts[c] for c in self.labels]


def _od_sheets(report, unresolved, scope):
    """Use the actual exit arms for shares even when several gates share a road arm."""
    destinations = sorted({arm for exits in report.od.values() for arm in exits})
    od_held = scope and not any(c["key"] == "od" and c["ok"] for c in scope.itc.get("checks", ()))
    # Matching route totals can still hide a pair of swapped destinations.
    # A failed journey comparison applies to the full shift until reviewed.
    score = report.context.get("validation") or {}
    conflict = any(
        score.get(k) for k in ("ambiguous", "missed", "extra", "possible_wrong_routes", "quarter_shifts")
    )
    scheduled = scope and scope.periods
    details = ["TTM site", "HSR ID", "Status", "Period"] if scheduled else []
    observations = {}
    if scheduled:
        periods = {i: p for _, p, first in scope.periods for i in range(first, first + 12)}
        for item in scope.itc.get("od_observations", ()):
            key = (item["start_local"], item["origin"], item["destination"])
            observations[key] = item
    labels = scope.labels if scheduled else report.classes

    def comparison(start, route, value):
        """A missing reference must remain blank, even if the tracked count is zero."""
        ref = observations.get((start, route["origin"], route["destination"]))
        if ref and ref["blind"]:
            return [None, None, "blind"]
        if value is None:
            return [None, None, "unavailable"]
        if not ref or ref["count"] is None:
            return [None, None, "missing"]
        count = ref["count"]
        if unresolved or report.unreviewed:
            return [count, None, "pending review"]
        return [count, value - count, "equal" if value == count else "different"]

    def rows(matrix):
        for i in sorted(scope.scheduled) if scheduled else range(report.n):
            start = (scope.origin + i * QUARTER).isoformat() if scheduled else report.label(i)
            location = (
                [scope.site["reference"], scope.site["id"], scope.status, periods[i]] if scheduled else []
            )
            for arm, ids in report.approaches.items():
                origin = report.interval(i, 1, ids)
                exits = report.od[arm]
                state = origin["coverage"]
                if scope:
                    state = scope.coverage(i, 1)
                if state == "complete" and any(
                    observations.get((start, r["origin"], r["destination"]), {}).get("blind")
                    for r in (report.routes[rid] for rid in ids)
                ):
                    state = "blind"
                reason = state
                if state == "complete":
                    if unresolved:
                        reason = "open exceptions"
                    elif len(exits) < 2:
                        reason = "single exit"
                    elif od_held:
                        reason = "OD review held"
                    elif conflict:
                        reason = "journey conflict"
                    elif not scope and len(report.od) < 2:
                        reason = "single origin"
                    elif not scope and (i, arm) in report.unreviewed:
                        reason = "pending journeys"
                    elif not origin["total"]:
                        reason = "zero origin"
                total = origin["total"] if state == "complete" else None
                denominator = total if reason == "complete" else None
                if matrix:
                    values = [
                        report.interval(i, 1, exits[d])["total"] if total is not None and d in exits else None
                        for d in destinations
                    ]
                    shares = [v / denominator if v is not None and denominator else None for v in values]
                    yield [start, arm, state, total, reason, *values, *shares, *location]
                else:
                    for rid in ids:
                        route = report.routes[rid]
                        tally = report.interval(i, 1, [rid]) if total is not None else None
                        value = tally["total"] if tally else None
                        share = value / denominator if denominator else None
                        if tally is None:
                            counts = [None] * len(labels)
                        elif scheduled:
                            counts = scope.class_counts(tally)
                        else:
                            counts = [tally["classes"].get(c, 0) for c in labels]
                        yield [
                            start,
                            arm,
                            rid,
                            report.arms[route["destination"]],
                            state,
                            value,
                            total,
                            share,
                            reason,
                            *location,
                            route["origin"],
                            route["destination"],
                            *(comparison(start, route, value) if scheduled else []),
                            *counts,
                        ]

    yield (
        "OD splits",
        [
            "Start",
            "Approach",
            "Route ID",
            "Departure",
            "Coverage",
            "Total",
            "Origin total",
            "Share",
            "Split check",
            *details,
            "Entry gate",
            "Exit gate",
            *(["Independent", "Difference", "Count check"] if scheduled else []),
            *("class_" + label for label in labels),
        ],
        rows(False),
    )
    yield (
        "OD matrix",
        [
            "Start",
            "Approach",
            "Coverage",
            "Origin total",
            "Split check",
            *("Count " + d for d in destinations),
            *("Share " + d for d in destinations),
            *details,
        ],
        rows(True),
    )


def _sheets(report, result, grid):
    context, plan = report.context, report.plan
    scope = _Scope(report, context["itc"]) if context.get("itc") else None

    def overview():
        yield [
            "Use",
            "Draft for review. Independent survey approval and the HSR release checks remain separate.",
        ]
        yield [
            "Survey status",
            scope.status if scope else "No HSR project checks supplied. Diagnostic replay only.",
        ]
        yield [
            "Recording tables",
            "Full recording including margins. TMC tables and peaks show recording coverage only.",
        ]
        if scope:
            yield [
                "Scope checks",
                "Current project checks at export time. A frozen recount locks the underlying review.",
            ]
            if scope.periods:
                yield [
                    "HSR tables",
                    "This shift only. Blank cells indicate missing or held counts. Compare the full project separately.",
                ]
                yield [
                    "Scheduled periods",
                    "Dubai 06:00–09:00, 12:00–15:00 and 17:00–20:00. Each period has 12 quarters.",
                ]
                yield [
                    "Totals",
                    "Filter to one level before summing. Movement, approach and junction rows overlap.",
                ]
        if plan.get("kind") == "weaving":
            yield [
                "Weaving",
                "OD splits list each route. The OD matrix combines parallel gates by named origin and exit arm.",
            ]
            yield [
                "OD shares",
                "Check Split check for held shares. The origin total includes every linked exit in that quarter.",
            ]
            if scope and scope.periods:
                yield [
                    "OD counts",
                    (
                        "OD splits use 15-minute Dubai exit intervals. Difference is the reviewed route count "
                        "minus the independent count. A blank can mean missing or blind. See Count check."
                    ),
                ]
                yield [
                    "OD classes",
                    (
                        "The class columns break down the video count. Independent gate counts cover all "
                        "classes combined. Equal counts alone cannot confirm a journey or its vehicle class."
                    ),
                ]
            yield [
                "OD gate review",
                (
                    "Whole recording. Each journey has an entry and an exit. Open markers can describe the same "
                    "vehicle. Keep both directions separate and check each gate against video."
                ),
            ]
        yield [
            "Raw evidence",
            "Keep the original videos, analysis, event ledger and review history with the survey package.",
        ]
        for key in (
            "camera_id",
            "camera_name",
            "site",
            "shift_id",
            "job_id",
            "source_id",
            "revision",
            "frozen",
            "evidence_note",
            "clock_verified",
            "continuous",
        ):
            if context.get(key) is not None:
                yield [key, str(context[key])]
        yield [
            "Clock",
            "Corrected Dubai exit time, inclusive start and exclusive end."
            if report.trusted
            else "Elapsed from shift start. Local survey time is unverified.",
        ]
        if report.trusted:
            yield ["Start", report.start.isoformat()]
            yield ["End (exclusive)", report.end.isoformat()]
        yield ["Clock correction (ms)", plan.get("clock_offset_ms", 0)]
        yield ["Traversal limit (s)", plan.get("max_travel_seconds", 120)]
        yield [
            "Candidate counts",
            "Includes pending movements and accepted corrections. Excludes open exceptions.",
        ]
        yield [
            "Coverage",
            "Blank totals indicate unverified, blind or partial coverage. A measured zero is numeric.",
        ]
        yield ["Peaks", "One common hour per complete three-hour period, with the earliest tied maximum."]
        for key in ("total", "pending", "unknown", "exceptions", "rejected"):
            yield [key, result[key]]
        for text in result["warnings"]:
            yield ["Review", text]
        if not context.get("validation"):
            yield ["Independent check", "No independent reference has been scored for this revision."]

    yield "Read me", ["Field", "Details"], overview()
    if scope:
        yield "Scope checks", ["Key", "Item", "Result", "Details"], scope.checks()
        if scope.periods:
            header = [
                "TTM site",
                "HSR ID",
                "Status",
                "Local date",
                "Period",
                "Start",
                "Level",
                "Approach",
                "Route ID",
                "Turn",
                "Departure",
                "Coverage",
                "Total",
                *("class_" + v for v in scope.labels),
            ]
            for mode, title in (("quarter", "HSR 15 min"), ("hourly", "HSR hourly"), ("peak", "HSR peaks")):
                yield title, header, scope.rows(mode)
    yield (
        "Movement plan",
        ["Location", "Kind", "Local dates", "Entry", "Origin", "Movement", "Exit", "Destination"],
        hsr_itc_graphics.movement_rows(grid),
    )
    yield (
        "Gates",
        ["Gate", "Arm", "Role", "Entry direction", "x1", "y1", "x2", "y2"],
        (
            [g["name"], report.arms[g["name"]], g.get("role", "both"), g["enter_direction"], *g["line"]]
            for g in plan["gates"]
        ),
    )
    if plan.get("perspective"):
        yield (
            "Perspective",
            ["Rectified corner", "Image x", "Image y"],
            (
                [name, *p]
                for name, p in zip(
                    ("Top left", "Top right", "Bottom right", "Bottom left"), plan["perspective"]
                )
            ),
        )
    yield (
        "Route totals",
        [
            "Route ID",
            "Origin",
            "Destination",
            "Turn",
            "Approach",
            "Departure",
            "Blind",
            "Candidates",
            *report.classes,
        ],
        (
            [
                r["route_id"],
                r["origin"],
                r["destination"],
                r["turn"],
                r["approach"],
                r["departure"],
                r["blind"],
                None if r["blind"] else r["total"],
                *(None if r["blind"] else r["classes"][c] for c in report.classes),
            ]
            for r in result["counts"]
        ),
    )

    def totals():
        for group, ids in report.groups():
            if not report.blind.isdisjoint(ids):
                yield [*group, None, *([None] * len(report.classes))]
                continue
            counts = Counter()
            for rid in ids:
                counts.update(report.tally[rid])
            yield [*group, counts.total(), *(counts[c] for c in report.classes)]

    fields = ["Level", "Approach", "Route ID", "Turn", "Departure"]
    yield "All candidates", [*fields, "Candidates", *report.classes], totals()
    head = ["Start", *fields, "Coverage", "Candidates", "Total", *report.classes]
    yield "TMC 15 min", head, report.interval_rows(range(report.n), 1)
    yield "TMC hourly", head, report.interval_rows(report.hours, 4)
    yield "Rolling 60 min", head, report.interval_rows(range(report.n - 3), 4)
    yield "Peak hours", ["Date", "Period", *head], report.peak_rows()

    if plan.get("kind") == "weaving":
        yield from _od_sheets(report, result["exceptions"], scope)
        yield (
            "OD gate review",
            [
                "Gate",
                "Arm",
                "Direction",
                "Routes",
                "Blind routes",
                "Draft pairs",
                "Accepted",
                "Sensitive",
                "Open markers",
            ],
            (
                [
                    r["gate"],
                    r["arm"],
                    r["side"],
                    r["routes"],
                    r["blind"],
                    r["paired"],
                    r["reviewed"],
                    r["sensitive"],
                    r["open"],
                ]
                for r in result["weaving_gates"]
            ),
        )

    if context.get("clips"):
        clip_fields = [
            "session_id",
            "epoch",
            "seq",
            "start_us",
            "duration",
            "offset_frames",
            "frames",
            "session_break",
            "sha",
            "evidence_id",
        ]
        yield (
            "Video inventory",
            clip_fields,
            ([clip.get(k) for k in clip_fields] for clip in context["clips"]),
        )

    keys = [
        "id",
        "session_id",
        "track_id",
        "ordinal",
        "kind",
        "reason",
        "route_id",
        "origin",
        "destination",
        "vehicle_class",
        "broad_class",
        "class_revision",
        "class_conflict",
        "entry_us",
        "exit_us",
        "entry_before",
        "entry_frame",
        "exit_before",
        "exit_frame",
        "unstable",
        "decision",
        "reviewer",
        "note",
    ]
    if report.trusted:
        keys.extend(["entry_time", "exit_time"])
    anchors = ("entry_before_clip", "entry_clip", "exit_before_clip", "exit_clip")
    attrs = ("epoch", "seq", "sha", "index", "seek")
    # Append evidence after the original columns so positional imports
    # keep their meanings. The proposal survives human class corrections.
    provenance = (
        "recovered",
        "field_vehicle_class",
        "class_method",
        "class_proposal",
        "class_support",
        "class_views",
        "class_native_votes",
        "class_field_track",
        "class_matched_frames",
        "class_observed_frames",
    )
    headings = ["Included", *keys, *(f"{key}_{attr}" for key in anchors for attr in attrs), *provenance]
    links = []
    if any(e.get("recovery") or e.get("recovery_partner") for e in report.events):
        links = [
            ("recovery", key)
            for key in (
                "method",
                "entry_track_id",
                "exit_track_id",
                "exit_ordinal",
                "gap_us",
                "entry_last_frame",
                "exit_first_frame",
                "entry_class",
                "exit_class",
            )
        ] + [("recovery_partner", key) for key in ("entry_track_id", "entry_ordinal")]
        headings.extend(f"{field}_{key}" for field, key in links)
    flags = [
        key
        for key in ("class_peer_count", "lane_boundary", "clipped_gate")
        if any(key in e for e in report.events)
    ]
    headings.extend(flags)
    event_rows = (
        [
            _included(e),
            *(e.get(k) for k in keys),
            *((e.get(k) or {}).get(a) for k in anchors for a in attrs),
            *(e.get(k) for k in provenance),
            *((e.get(field) or {}).get(key) for field, key in links),
            *(e.get(key) for key in flags),
        ]
        for e in report.events
    )
    for page in range(1 + (max(1, len(report.events)) - 1) // _LEDGER_ROWS):
        title = "Event ledger" if not page else f"Event ledger {page + 1}"
        yield title, headings, islice(event_rows, _LEDGER_ROWS)

    validation = context.get("validation")
    if validation:
        yield (
            "Independent check",
            ["Metric", "Value"],
            ([key, value] for key, value in validation.items() if not isinstance(value, (dict, list))),
        )
        for title, key, columns in (
            (
                "Check by movement",
                "routes",
                ["route_id", "reference", "predicted", "matched", "missed", "extra", "precision", "recall"],
            ),
            ("Check by class", "class_confusion", ["reference", "predicted", "total"]),
            ("Possible wrong routes", "wrong_examples", ["row", "event_id", "reference", "predicted"]),
        ):
            yield title, columns, ([row[k] for k in columns] for row in validation.get(key, ()))


def _column_width(title, name):
    if name in ("Details", "Value", "note", "class_native_votes"):
        return 90
    if name in ("evidence_id", "id") or name.endswith("sha"):
        return 72
    if name in ("session_id", "epoch", "shift_id") or name.endswith("_epoch"):
        return 42
    if name in ("Start", "Approach", "Departure", "Turn", "Route ID", "Item", "Field", "Key", "Metric"):
        return 32
    if name.endswith("_time"):
        return 38
    if title.startswith("Event ledger") and name in (
        "origin",
        "destination",
        "reason",
        "class_method",
        "field_vehicle_class",
    ):
        return 30
    return 17


def workbook(plan, events, context):
    """Return one review workbook. Never overwrite the source evidence or an HSR return."""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.worksheet import Worksheet

    report = _Report(plan, events, context)
    result = report.result()
    book = Workbook(write_only=True)
    book.properties.title = "Turning movement counts | Draft"
    header, warning = PatternFill("solid", fgColor="123B52"), PatternFill("solid", fgColor="FFF0CE")
    bold = Font(b=True, color="FFFFFF")
    linked = (context.get("itc") or {}).get("site") or {}
    site = str(linked.get("reference") or context.get("site") or context["camera_id"])
    if linked and not all(linked.get(k) for k in ("confirmed", "crs", "confirmation")):
        site += " (provisional)"
    kind = "OD" if plan.get("kind") == "weaving" else "TMC"
    first_day = report.start.date()
    last_day = (report.end - timedelta(microseconds=1)).date()
    dates = [(first_day + timedelta(days=i)).isoformat() for i in range((last_day - first_day).days + 1)]
    # Dense diagrams use the first token as a key. Multiword IDs need an
    # explicit legend code to prevent collisions such as "A B" + "C" vs "A" + "B C".
    coded = any(" " in rid for rid in report.routes)
    labels = [
        (f"R{i:03}  " if coded else "") + r["id"] + " " + r["turn"] for i, r in enumerate(plan["routes"], 1)
    ]
    grid = {
        (kind, site, date, label): (r["origin"], r["destination"])
        for date in (dates if report.trusted else ["Unverified"])
        for label, r in zip(labels, plan["routes"])
    }
    info = SimpleNamespace(sites=[])
    for title, headings, rows in _sheets(report, result, grid):
        sheet = book.create_sheet(title)
        sheet.freeze_panes = "G2" if title.startswith("HSR ") else "B2"
        sheet.sheet_view.showGridLines = False
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = Worksheet.PAPERSIZE_A3
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.print_title_rows = "1:1"
        sheet.oddFooter.left.text = "TMC draft for review   /   &A"
        sheet.oddFooter.right.text = "Page &P of &N"
        sheet.row_dimensions[1].height = 24
        cells = []
        for col, name in enumerate(headings, 1):
            letter = get_column_letter(col)
            width = _column_width(title, name)
            sheet.column_dimensions[letter].width = max(width, len(name) + 5)
            item = WriteOnlyCell(sheet, value=name)
            item.fill, item.font = header, bold
            cells.append(item)
        if title == "Movement plan":
            hsr_itc_graphics.configure_sheet(sheet, headings, info, grid, {})
            if not report.trusted:
                sheet.oddFooter.left.text = "Draft   /   Unverified recording time"
        sheet.append(cells)
        last = 1
        for last, row in enumerate(rows, 2):
            coordinate = title == "Scope checks" and row[0] == "site" and row[1] in ("easting", "northing")
            for i, value in enumerate(row):
                if isinstance(value, str):
                    value = ILLEGAL_CHARACTERS_RE.sub("\ufffd", value)
                    cell = WriteOnlyCell(sheet, value=value)
                    cell.data_type = (
                        "s"  # Keep user labels and evidence notes literal, even if they start with '='.
                    )
                    if (headings[i] in ("Coverage", "Split check") and value != "complete") or (
                        headings[i] in ("Status", "Result") and value == "held"
                    ):
                        cell.fill = warning
                    if (
                        title in ("Read me", "Scope checks", "Movement plan")
                        or len(value) > sheet.column_dimensions[get_column_letter(i + 1)].width - 2
                    ):
                        width = sheet.column_dimensions[get_column_letter(i + 1)].width
                        height = max(34, 17 * (1 + len(value) // max(1, int(width * 0.89))))
                        dims = sheet.row_dimensions[last]
                        dims.height = max(dims.height or 0, min(height, 400))
                        cell.alignment = Alignment(wrap_text=True, vertical="center")
                    row[i] = cell
                elif value is not None and title.startswith("OD ") and headings[i].startswith("Share"):
                    cell = WriteOnlyCell(sheet, value=value)
                    cell.number_format = "0.00%"
                    row[i] = cell
                elif coordinate and headings[i] == "Details":
                    cell = WriteOnlyCell(sheet, value=value)
                    cell.number_format = "0.00"
                    row[i] = cell
            sheet.append(row)
        if title not in ("Read me", "Movement plan") and last > 1:
            sheet.auto_filter.ref = f"A1:{get_column_letter(len(headings))}{last}"
    hsr_itc_graphics.add_graphics(book, info, grid, {}, {})
    out = BytesIO()
    book.save(out)
    return out.getvalue()
