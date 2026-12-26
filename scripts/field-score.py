"""Score one field shift against an independently enumerated and linked passage list.

No models, local databases, camera connections, or nearest-time matching are used.
See docs/FIELD_SCORING.md for the CSV schemas and denominator conventions.
"""

from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from typing import NamedTuple
from zipfile import BadZipFile, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from study_classification.itc import DETAILED_CLASSES, REVIEW_CLASSES  # noqa: E402

LABELS = REVIEW_CLASSES
DIRECTIONS = ("negative_to_positive", "positive_to_negative")
EVENTS = (
    "camera_id shift_id session_id track_id crossing_index crossed_utc direction "
    "epoch sequence origin automatic_class effective_class revision crossed_dubai"
).split()
REFERENCE = "camera_id shift_id reference_id crossed_utc direction human_class".split()
LINKS = "camera_id shift_id session_id track_id crossing_index reference_id relation".split()
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
MAX_MANIFEST = 32 * 1024**2


class Event(NamedTuple):
    direction: str
    automatic: str
    effective: str
    revision: int


class Reference(NamedTuple):
    direction: str
    label: str


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _json_object(items):
    obj = dict(items)
    _check(len(obj) == len(items), "Ambiguous manifest with repeated JSON keys")
    return obj


def _stamp(value, offset=0):
    _check(isinstance(value, str), "Missing timestamp")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Expected an ISO timestamp with timezone") from exc
    _check(stamp.utcoffset() == timedelta(hours=offset), "Unexpected timezone or missing offset")
    return stamp


def _integer(value, *, positive=False):
    _check(re.fullmatch(r"0|[1-9]\d{0,18}", value, re.ASCII), "Noncanonical event index or revision")
    n = int(value)
    _check(not positive or n > 0, "Track and crossing indices must be positive")
    return n


def _key(row):
    _check(ID.fullmatch(row["session_id"]), "Missing or invalid session ID")
    return (
        row["session_id"],
        _integer(row["track_id"], positive=True),
        _integer(row["crossing_index"], positive=True),
    )


def _records(file, columns, name, scope, checksums):
    """Digest exactly the bytes being parsed, including line endings and any BOM."""
    digest = sha256()

    def lines():
        while raw := file.readline(65537):
            _check(len(raw) <= 65536, f"Overlong line in {name}")
            digest.update(raw)
            yield raw.decode("utf-8")

    reader = csv.reader(lines(), strict=True)
    header = next(reader, [])
    if header:
        header[0] = header[0].removeprefix("\ufeff")
    _check(header == columns, f"Unexpected {name} header. Expected {','.join(columns)}")
    for fields in reader:
        _check(len(fields) == len(columns), f"Malformed {name} row {reader.line_num}")
        _check(tuple(fields[:2]) == scope, f"Camera or shift mismatch in {name} row {reader.line_num}")
        yield dict(zip(columns, fields, strict=True))
    checksums[name] = digest.hexdigest()


def _predictions(path, scope, digests, filename, labels):
    events = {}
    directions = Counter()
    origins = Counter()
    with ZipFile(path, "r") as package:
        entries = package.namelist()
        for entry in ("manifest.json", filename):
            _check(entries.count(entry) == 1, f"Expected exactly one {entry} at the ZIP root")
        _check(package.getinfo("manifest.json").file_size <= MAX_MANIFEST, "Oversized manifest")
        raw = package.read("manifest.json")
        digests["manifest.json"] = sha256(raw).hexdigest()
        manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object)
        _check(
            type(manifest["schema_version"]) is int and manifest["schema_version"] == 1,
            "Unsupported field package",
        )
        selected = manifest["scope"]
        _check((selected["camera_id"], selected["shift_id"]) == scope, "ZIP camera or shift mismatch")
        _check(
            isinstance(selected.get("line"), list) and len(selected["line"]) == 4,
            "A configured counting line is required for passage scoring",
        )
        start, end = _stamp(selected["start_utc"]), _stamp(selected["end_utc"])
        _check(end > start, "Invalid shift interval")
        receipt = manifest["files"][filename]
        with package.open(filename) as stream:
            for row in _records(stream, EVENTS, filename, scope, digests):
                key = _key(row)
                _check(key not in events, "Repeated event key in events.csv")
                at = _stamp(row["crossed_utc"])
                _check(
                    start <= at < end and _stamp(row["crossed_dubai"], 4) == at,
                    "Shift event timestamp is outside coverage or inconsistent",
                )
                _check(row["origin"] in ("live", "backfill"), "Invalid event origin")
                _check(row["direction"] in DIRECTIONS, "Invalid exported direction")
                automatic, effective = row["automatic_class"], row["effective_class"]
                revision = _integer(row["revision"])
                _check(automatic in labels and effective in labels, "Invalid exported class for the selected scheme")
                _check(revision > 0 or automatic == effective, "Effective label changed without a revision")
                events[key] = Event(row["direction"], automatic, effective, revision)
                directions[row["direction"]] += 1
                origins[row["origin"]] += 1
        _check(receipt["sha256"] == digests[filename], f"{filename} SHA-256 mismatch")
        _check(
            all(type(n) is int and n == len(events) for n in (receipt["rows"], selected["events"])),
            "Event count differs from manifest",
        )
        _check(dict(directions) == manifest["events_by_direction"], "Manifest direction totals differ")
    coverage = manifest["coverage"]
    return (
        events,
        start,
        end,
        dict(
            gaps=len(coverage["gaps"]),
            backfills=len(coverage["backfills"]),
            uncovered_over_250ms=len(coverage["uncovered_over_250ms"]),
            events_by_origin=dict(origins),
        ),
    )


def _reference(path, scope, digests, start, end, labels):
    refs = {}
    with path.open("rb") as stream:
        for row in _records(stream, REFERENCE, "reference.csv", scope, digests):
            rid = row["reference_id"]
            _check(ID.fullmatch(rid) and rid not in refs, "Invalid or repeated reference_id")
            _check(start <= _stamp(row["crossed_utc"]) < end, "Reference outside declared shift bounds")
            _check(row["direction"] in DIRECTIONS, "Invalid human direction")
            _check(row["human_class"] in labels, "Invalid human class for the selected scheme")
            refs[rid] = Reference(row["direction"], row["human_class"])
    return refs


def _links(path, scope, digests, refs, events):
    links, primary, duplicates = {}, set(), set()
    with path.open("rb") as stream:
        for row in _records(stream, LINKS, "links.csv", scope, digests):
            key = _key(row)
            _check(key in events, "Link refers to a nonexistent event")
            _check(key not in links, "One event has multiple links")
            rid, relation = row["reference_id"], row["relation"]
            _check(relation in ("primary", "duplicate", "spurious"), "Invalid relation")
            if relation == "spurious":
                _check(not rid, "Spurious events must have a blank reference_id")
            else:
                _check(rid in refs, "Link refers to a nonexistent reference")
                if relation == "primary":
                    _check(rid not in primary, "More than one primary link to the same passage")
                    primary.add(rid)
                else:
                    duplicates.add(rid)
            links[key] = (rid, relation)
    _check(duplicates <= primary, "A duplicate requires a primary event for the same passage")
    _check(len(links) == len(events), "Every prediction requires one explicit disposition")
    return links, primary


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def _metrics(refs, events, links, primary, *, reviewed, labels):
    known = tuple(label for label in labels if label != "UNKNOWN")
    rows = (*labels, "DUPLICATE", "SPURIOUS")
    matrix = {y: dict.fromkeys((*labels, "MISSED"), 0) for y in rows}
    for key, (rid, relation) in links.items():
        actual = refs[rid].label if relation == "primary" else relation.upper()
        prediction = events[key].effective if reviewed else events[key].automatic
        matrix[actual][prediction] += 1
    for rid, ref in refs.items():
        if rid not in primary:
            matrix[ref.label]["MISSED"] += 1
    per_class = {}
    for vehicle in known:
        tp = matrix[vehicle][vehicle]
        support = sum(matrix[vehicle].values())
        predicted = sum(matrix[y][vehicle] for y in rows if y != "UNKNOWN")
        per_class[vehicle] = dict(
            reference=support,
            scored_predictions=predicted,
            true_positive=tp,
            false_positive=predicted - tp,
            false_negative=support - tp,
            precision=_ratio(tp, predicted),
            recall=_ratio(tp, support),
        )
    known_matched = sum(matrix[y][x] for y in known for x in labels)
    correct = sum(matrix[y][y] for y in known)
    eligible = sum(sum(matrix[y].values()) for y in known)
    resolved = known_matched - sum(matrix[y]["UNKNOWN"] for y in known)
    unresolved = sum(matrix[y]["UNKNOWN"] for y in rows)
    return dict(
        known_human_matched=known_matched,
        known_human_total=eligible,
        resolved_on_known_references=resolved,
        classification_coverage_on_known_references=_ratio(resolved, eligible),
        correct_fraction_on_known_references=_ratio(correct, eligible),
        correct_class_on_known_matched=correct,
        class_accuracy_on_known_matched=_ratio(correct, known_matched),
        unresolved_predictions=unresolved,
        unresolved_fraction=_ratio(unresolved, len(events)),
        unresolved_on_known_matched=known_matched - resolved,
        per_class=per_class,
        confusion_human_rows_prediction_columns=matrix,
    )


def score(package, reference, links, *, camera, shift, complete_independent_reference=False, taxonomy="field"):
    _check(complete_independent_reference is True, "Declare a complete independent held-out reference")
    _check(re.fullmatch(r"cam(?:0[1-9]|1[0-9]|2[0-2])", camera), "Invalid camera_id")
    _check(ID.fullmatch(shift) and shift != "legacy", "A single identifiable shift is required")
    scope = (camera, shift)
    digests = {}
    _check(taxonomy in ("field", "itc"), "Select field or itc classification")
    labels = DETAILED_CLASSES if taxonomy == "itc" else LABELS
    filename = "itc_events.csv" if taxonomy == "itc" else "events.csv"
    events, start, end, coverage = _predictions(Path(package), scope, digests, filename, labels)
    refs = _reference(Path(reference), scope, digests, start, end, labels)
    joined, primary = _links(Path(links), scope, digests, refs, events)
    matched = len(primary)
    relations = Counter(r for _, r in joined.values())
    directions = {d: dict.fromkeys(DIRECTIONS, 0) for d in DIRECTIONS}
    for key, (rid, relation) in joined.items():
        if relation == "primary":
            directions[refs[rid].direction][events[key].direction] += 1
    correct_direction = sum(directions[d][d] for d in DIRECTIONS)
    known = sum(ref.label != "UNKNOWN" for ref in refs.values())
    return dict(
        schema_version=1,
        taxonomy=taxonomy,
        scope=dict(camera_id=camera, shift_id=shift, start_utc=start.isoformat(), end_utc=end.isoformat()),
        input_sha256=digests,
        coverage=coverage,
        independent_complete_reference_operator_declared=True,
        field_accepted=False,
        passages=dict(
            references=len(refs),
            known_human_class=known,
            unknown_human_class=len(refs) - known,
            predictions=len(events),
            matched=matched,
            missed=len(refs) - matched,
            spurious=relations["spurious"],
            duplicates=relations["duplicate"],
            precision=_ratio(matched, len(events)),
            recall=_ratio(matched, len(refs)),
            direction_errors=matched - correct_direction,
            direction_accuracy_on_matched=_ratio(correct_direction, matched),
            direction_confusion_human_rows_prediction_columns=directions,
        ),
        automatic=_metrics(refs, events, joined, primary, reviewed=False, labels=labels),
        assisted_including_human_reviews=dict(
            events_with_manual_revision=sum(e.revision > 0 for e in events.values()),
            changed_event_labels=sum(e.automatic != e.effective for e in events.values()),
            **_metrics(refs, events, joined, primary, reviewed=True, labels=labels),
        ),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("package", "reference", "links"):
        parser.add_argument("--" + argument, type=Path, required=True)
    parser.add_argument("--camera", required=True)
    parser.add_argument("--shift", required=True)
    parser.add_argument("--taxonomy", choices=("field", "itc"), default="field",
                        help="Use itc for the detailed itc_events.csv and a matching reference list.")
    parser.add_argument(
        "--complete-independent-reference",
        action="store_true",
        required=True,
        help="Confirm the reference covers the entire interval and was independently prepared and held out.",
    )
    args = parser.parse_args(argv)
    try:
        result = score(**vars(args))
    except (
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        csv.Error,
        OSError,
        RuntimeError,
        BadZipFile,
    ) as error:
        parser.error(f"Scoring refused. {error}")
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
