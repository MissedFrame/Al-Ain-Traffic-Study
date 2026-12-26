"""Compare a fully observed TMC reference with draft events from the same closed shift.

Use both crossing times and the exact directed route. Assign observations only
once, before comparing the two exit quarters. A wrong movement is both a miss
and an extra, even if the net totals agree.
"""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta
from hashlib import sha256
import json

from .hsr_project import DUBAI, quarter


def _metrics(actual, predicted, matches):
    return dict(
        reference=actual,
        predicted=predicted,
        matched=matches,
        missed=actual - matches,
        extra=predicted - matches,
        precision=matches / predicted if predicted else None,
        recall=matches / actual if actual else None,
    )


def _assign(edges):
    """Minimum timing error among maximum-cardinality pairs, per connected component."""
    # Explicit residual edges let a later row reclaim an earlier nearest candidate.
    # Splitting first avoids scanning the entire survey for each individual journey.
    adjacent = defaultdict(list)
    for i, j, cost in edges:
        adjacent[i].append((~j, cost))
        adjacent[~j].append((i, cost))

    while adjacent:
        start = next(iter(adjacent))
        todo = [start]
        seen = {start}
        source, sink = "source", "sink"
        graph = defaultdict(dict)
        while todo:
            key = todo.pop()
            if key >= 0:
                graph[source][key] = 0
            else:
                graph[key][sink] = 0
            for other, cost in adjacent.pop(key):
                if key >= 0:
                    graph[key][other] = cost
                if other not in seen:
                    seen.add(other)
                    todo.append(other)
        if len(seen) > 256:
            raise ValueError("Too many overlapping journeys. Check the timestamps or reduce the tolerance.")
        while True:
            distance, prev, pending = {source: 0}, {}, deque([source])
            while pending:
                here = pending.popleft()
                for there, cost in graph[here].items():
                    value = distance[here] + cost
                    if value < distance.get(there, float("inf")):
                        distance[there], prev[there] = value, here
                        if there != sink:
                            pending.append(there)
            if sink not in prev:
                break
            node = sink
            while node != source:
                before = prev[node]
                graph[node][before] = -graph[before].pop(node)
                node = before
        for node in seen:
            if node < 0:
                for dest in graph[node]:
                    if dest != sink:
                        yield dest, ~node


def _pairs(reference, predictions, tol):
    timeline = sorted((p["session_id"], p["exit_us"], i) for i, p in enumerate(predictions))
    same, other = [], []
    refs, preds = Counter(), Counter()
    visited = 0
    for i, row in enumerate(reference):
        session, exit_us = row["session_id"], row["exit_us"]
        lo = bisect_left(timeline, (session, exit_us - tol))
        hi = bisect_right(timeline, (session, exit_us + tol, len(predictions)))
        visited += hi - lo
        if hi - lo > 512 or visited > 250_000:
            raise ValueError("Too many timing candidates. Check the observer clock or reduce the tolerance.")
        for _, timestamp, j in timeline[lo:hi]:
            p = predictions[j]
            delta = abs(row["entry_us"] - p["entry_us"])
            if delta <= tol:
                candidates = same if row["route_id"] == p["route_id"] else other
                candidates.append((i, j, delta + abs(timestamp - exit_us)))
                refs[i] += 1
                preds[j] += 1
    matched = sorted(_assign(same))
    missed = set(range(len(reference))) - {i for i, _ in matched}
    extra = set(range(len(predictions))) - {j for _, j in matched}
    wrong = sorted(_assign((i, j, d) for i, j, d in other if i in missed and j in extra))
    ambiguous = sum(refs[i] > 1 or preds[j] > 1 for i, j in matched)
    return matched, missed, extra, wrong, ambiguous


def _check_reference(reference, sessions, durations, classes, routes):
    if not isinstance(reference, list) or len(reference) > 100_000:
        raise ValueError("Use a list of at most 100,000 independently observed journeys.")
    required = {"session_id", "route_id", "entry_us", "exit_us", "vehicle_class"}
    for i, r in enumerate(reference, 1):
        if (
            not isinstance(r, dict)
            or r.keys() != required
            or any(not isinstance(r[k], str) for k in ("session_id", "route_id", "vehicle_class"))
            or r["session_id"] not in sessions
            or r["route_id"] not in routes
            or r["vehicle_class"] not in classes
        ):
            raise ValueError(
                f"Reference row {i} needs a registered session, route and class plus both times."
            )
        limit = durations.get(r["session_id"], 2**63 - 1)
        if (
            type(r["entry_us"]) is not int
            or type(r["exit_us"]) is not int
            or not 0 <= r["entry_us"] < r["exit_us"] <= limit
        ):
            raise ValueError(f"Reference row {i} needs ordered integer microseconds inside the session.")


def evaluate(predictions, context, routes, classes, reference, tolerance_ms):
    """Return JSON-safe aggregates and a bounded list of discrepancies for review."""
    if type(tolerance_ms) is not int or not 0 <= tolerance_ms <= 5000:
        raise ValueError("Choose a whole number of milliseconds from 0 to 5,000.")
    sessions = set(context["sessions"])
    durations = context.get("session_durations_us") or {}
    _check_reference(reference, sessions, durations, classes, routes)
    matched, missed, extra, wrong, ambiguous = _pairs(reference, predictions, tolerance_ms * 1000)
    starts = context.get("session_starts") or {}
    trusted = bool(context.get("clock_verified") and sessions and sessions <= starts.keys())
    if trusted:
        clocks = {sid: datetime.fromisoformat(starts[sid]).astimezone(DUBAI) for sid in sessions}

    def bin_key(item):
        sid = item["session_id"]
        if trusted:
            return item["route_id"], quarter(clocks[sid] + timedelta(microseconds=item["exit_us"]))
        return item["route_id"], sid, item["exit_us"] // 900_000_000

    a_counts = Counter(r["route_id"] for r in reference)
    b_counts = Counter(p["route_id"] for p in predictions)
    hits = Counter(reference[i]["route_id"] for i, _ in matched)
    movement = [dict(route_id=rid, **_metrics(a_counts[rid], b_counts[rid], hits[rid])) for rid in routes]
    shift = sum(bin_key(reference[i]) != bin_key(predictions[j]) for i, j in matched)
    err = Counter(map(bin_key, predictions))
    err.subtract(map(bin_key, reference))
    absolute = sum(abs(e) for e in err.values())
    classes_found = Counter(
        (reference[i]["vehicle_class"], predictions[j]["vehicle_class"]) for i, j in matched
    )
    correct = sum(n for (a, b), n in classes_found.items() if a == b and a != "UNKNOWN")
    unresolved = sum(n for pair, n in classes_found.items() if "UNKNOWN" in pair)
    confusion = [dict(reference=a, predicted=b, total=n) for (a, b), n in sorted(classes_found.items())]
    # Reference positions are one-based and stay stable within the supplied, hashed sheet.
    problems = [
        dict(
            row=i + 1,
            event_id=predictions[j]["id"],
            reference=reference[i]["route_id"],
            predicted=predictions[j]["route_id"],
        )
        for i, j in wrong[:100]
    ]
    return dict(
        **_metrics(len(reference), len(predictions), len(matched)),
        routes=movement,
        tolerance_ms=tolerance_ms,
        possible_wrong_routes=len(wrong),
        ambiguous=ambiguous,
        class_correct=correct,
        class_unresolved=unresolved,
        class_wrong=len(matched) - correct - unresolved,
        class_confusion=confusion,
        quarter_shifts=shift if trusted else None,
        bin_basis="Dubai exit" if trusted else "session elapsed exit",
        absolute_error=absolute,
        wape=absolute / len(reference) if reference else None,
        wrong_examples=problems,
        missed_rows=[i + 1 for i in sorted(missed)[:100]],
        extra_ids=[predictions[j]["id"] for j in sorted(extra)[:100]],
        reference_sha256=sha256(
            json.dumps(reference, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )
