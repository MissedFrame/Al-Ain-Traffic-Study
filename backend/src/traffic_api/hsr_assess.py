"""Cross-check a local HSR handover against its evidence and optional reviewer schema."""

from collections import Counter, defaultdict
import csv
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from itertools import zip_longest
import json
from math import isclose
from types import SimpleNamespace
from zipfile import ZipFile

from openpyxl import load_workbook
from pydantic import Field

from .hsr_atc import COLUMNS
from .hsr_project import Project, Strict
from .hsr_survey import routes


class Reference(Strict):
    """A separately supplied description of required Excel tabs, ordered headers and mappings."""
    project_id: str = Field(min_length=1)
    approval_reference: str = Field(min_length=1)
    video_classes: dict[str, str] = Field(min_length=1)
    tube_classes: dict[str, str] = Field(min_length=1)
    sheets: dict[str, list[str]] = Field(min_length=3)


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _equal(cell, value):
    if cell is None:
        return value == ""
    if isinstance(cell, bool):
        # csv.writer serializes Excel's native Boolean as exactly "True" or "False".
        return str(cell) == value
    if isinstance(cell, (float, int)):
        return isclose(cell, float(value), rel_tol=1e-14, abs_tol=1e-10)
    return cell == value


def _sheets(z):
    _require(z.getinfo("survey.xlsx").file_size <= 256 * 1024**2, "Workbook too large")
    content = BytesIO(z.read("survey.xlsx"))
    with ZipFile(content) as inner:
        _require(sum(i.file_size for i in inner.infolist()) <= 1024**3, "Expanded workbook too large")
    book = load_workbook(content, read_only=True, data_only=False, keep_links=False)
    headers, counts = {}, {}
    try:
        expected = {name[:-4] for name in z.namelist() if name.endswith(".csv") and "/" not in name}
        _require(set(book.sheetnames) == expected, "Workbook and CSV inventory differ")
        for sheet in book:
            name = sheet.title
            with TextIOWrapper(z.open(name + ".csv"), encoding="utf-8", newline="") as stream:
                count = -1
                for count, (cells, row) in enumerate(zip_longest(sheet.rows, csv.reader(stream))):
                    _require(cells is not None and row is not None and len(cells) <= len(row),
                             f"Row shape mismatch in {name}")
                    if count == 0:
                        headers[name] = row
                    _require(len(row) == len(headers[name]) and all(
                        (cell is None or cell.data_type != "f") and _equal(cell.value if cell else None, value)
                        for cell, value in zip_longest(cells, row)
                    ), f"CSV and workbook mismatch in {name} row {count + 1}")
                _require(count >= 0, f"Missing header in {name}")
                counts[name] = count
    finally:
        book.close()
    return headers, counts


def _raw(z, maps, expected):
    raw = defaultdict(Counter)
    with TextIOWrapper(z.open("raw/atc.csv"), encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream)
        _require(next(reader, None) == [*COLUMNS, "in_schedule"], "Invalid normalized ATC header")
        for link, start, direction, source, count, scheduled in reader:
            key = "ATC", link, start, direction
            _require(scheduled == str(key in expected), "ATC schedule flag disagrees with plan")
            _require(source and count.isascii() and count.isdecimal() and len(count) <= 9,
                     "Invalid normalized ATC observation")
            # Keep source keys (including explicit zeros) until completeness has been checked.
            _require(source not in raw[key], "Duplicate normalized ATC observation")
            raw[key][source] = int(count)
    for key in raw.keys() - expected.keys():
        del raw[key]  # Preserve off-schedule evidence in the archive only.
    with z.open("raw/video-events.ndjson") as stream:
        for line in stream:
            item = json.loads(line)
            if item["excluded_reason"] is None:
                r = item["event"]
                _require(r["kind"] in ("TMC", "OD"), "Invalid video event kind")
                key = r["kind"], r["location_id"], r["start_local"], r["movement"]
                raw[key][maps["video_classes"].get(r["study_class"], "UNKNOWN")] += 1
    return raw


def _atc_counts(row, sources, mapping, codes):
    """Reconstruct coverage before merging multiple counter codes into one reported class."""
    missing = mapping.keys() - sources.keys()
    state = "missing" if not sources else "partial" if missing else "complete"
    _require(row["coverage"] == state, "ATC coverage disagrees with source observations")
    _require(row.get("missing_source_classes") == ", ".join(sorted(missing)),
             "ATC missing source classes disagree with evidence")
    _require(bool(row["observed_total"]) == bool(sources), "ATC total presence disagrees with evidence")
    counts = Counter()
    for source, count in sources.items():
        counts[mapping.get(source, "UNKNOWN")] += count
    incomplete = {mapping[source] for source in missing}
    for column in codes:
        label = column[6:]
        present = label not in incomplete and (state == "complete" or label in counts)
        _require(bool(row[column]) == present, "ATC class presence disagrees with evidence")
    return counts


def _counts(z, plan, maps, quality):
    calibration = json.loads(z.read("handover/calibration.json"))
    expected = {}
    for s in plan.sites:
        if s.kind == "ATC":
            paths = {direction: ("", "") for direction in s.directions}
        else:
            spec = SimpleNamespace(**calibration[s.camera_id]) if s.camera_id in calibration else None
            paths = {name: pair for pair, name in routes(spec).items()}
        for start in plan.quarters(s):
            for name, pair in paths.items():
                expected[s.kind, s.id, start.isoformat(), name] = pair
    raw = _raw(z, maps, expected)
    result = {}
    for kind in ("ATC", "TMC", "OD"):
        states = Counter()
        total = unknown = 0
        with TextIOWrapper(z.open(kind + ".csv"), encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            codes = [c for c in reader.fieldnames if c.startswith("class_")]
            mapping = maps["tube_classes" if kind == "ATC" else "video_classes"]
            _require(codes == ["class_" + v for v in sorted(set(mapping.values()) - {"UNKNOWN"})] +
                     ["class_UNKNOWN"], "Class columns differ from the mapping")
            for r in reader:
                key = kind, r["location_id"], r["start_local"], r.get("direction", r.get("movement"))
                _require(expected.pop(key, None) == (r["origin"], r["destination"]),
                         "Unscheduled, duplicate or mismatched route")
                observed = raw.pop(key, Counter())
                if kind == "ATC":
                    observed = _atc_counts(r, observed, mapping, codes)
                state = r["coverage"]
                states[state] += 1
                if state == "complete":
                    _require(all(r[c] for c in codes) and r["observed_total"], "Blank complete interval")
                if state == "missing":
                    _require(not any(r[c] for c in codes) and not r["observed_total"], "Filled missing interval")
                for c in codes:
                    _require(not r[c] or int(r[c]) == observed[c[6:]], "Class count disagrees with evidence")
                amount = sum(observed.values())
                _require(int(r["observed_total"] or 0) == amount, "Total disagrees with evidence")
                total += amount
                unknown += observed["UNKNOWN"]
        _require(states == Counter(quality["coverage"][kind]), "Coverage totals differ")
        result[kind] = dict(rows=sum(states.values()), observed=total, unknown=unknown)
    _require(not expected and not raw, "Missing route or unmatched evidence")
    return result


def assess(z, reference=None):
    """Call after verifying the manifest on the same ZipFile handle."""
    manifest = json.loads(z.read("manifest.json"))
    plan = Project.model_validate_json(z.read("handover/plan.json"))
    quality = json.loads(z.read("quality.json"))
    maps = json.loads(z.read("class-map.json"))
    check = json.loads(z.read("submission-check.json"))
    _require(manifest["project_id"] == quality["project_id"] == plan.project_id and
             manifest["quality"] == quality and manifest["interval_minutes"] == 15 and
             manifest["timezone"] == "Asia/Dubai" and check["certified"] is quality["certified"] is False,
             "Invalid project identity, timing or status")
    _require(maps["video_classes"] == plan.mapping.video_classes and
             (not plan.mapping.tube_classes or plan.mapping.tube_classes == maps["tube_classes"]) and
             maps["approval_reference"] == plan.mapping.approval_reference, "Plan and class map differ")
    blockers = dict(check["blockers"])
    blockers["authority"] = "Project-specific ITC acceptance remains external."
    headers, counts = _sheets(z)
    totals = _counts(z, plan, maps, quality)
    inventory = {f["path"]: f["sha256"] for f in manifest["files"]}
    video = {k: v for k, v in inventory.items() if k.startswith("raw/video/")}
    with z.open("handover/segments.ndjson") as stream:
        segments = {"raw/video/" + r["file"]: r["sha256"] for r in map(json.loads, stream)}
    _require(len(video) == manifest["raw_video_files"] and (not video or video == segments),
             "Raw recording inventory differs from segment evidence")
    if any(s.camera_id for s in plan.sites) and not video:
        blockers["video"] = "Original video absent."
    for entry in json.loads(z.read("raw/tubes.json")):
        _require(inventory.get(entry["path"]) == entry["sha256"], "Missing original tube CSV")
        counter = entry.get("counter", {})
        if counter.get("native_path"):
            _require(inventory.get(counter["native_path"]) == counter["profile"]["native_sha256"],
                     "Incorrect native counter attachment")
    comparison = None
    if reference is not None:
        if isinstance(reference, str):
            reference = reference.encode("utf-8")
        ref = Reference.model_validate_json(reference)
        _require({"ATC", "TMC", "OD"} <= ref.sheets.keys(), "Reference requires ATC, TMC and OD headers")
        differences = [name for name, head in ref.sheets.items() if headers.get(name) != head]
        if ref.project_id != plan.project_id or ref.approval_reference != plan.mapping.approval_reference:
            differences.append("project or approval reference")
        if ref.video_classes != maps["video_classes"] or ref.tube_classes != maps["tube_classes"]:
            differences.append("class mapping")
        comparison = dict(sha256=sha256(reference).hexdigest(), matched=not differences, differences=differences)
        if differences:
            blockers["reference"] = "Resolve differences from the supplied reviewer specification."
    else:
        blockers["reference"] = "No reviewer specification supplied."
    return dict(status="draft", certified=False, project=plan.project_id, checked_members=len(inventory),
                workbook_rows=counts, evidence_totals=totals, raw_video_files=len(video),
                specification=comparison, blockers=blockers)
