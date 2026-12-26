"""Local cross-shift TMC review package. Always a draft, even with every site reconciled."""

import csv
from codecs import BOM_UTF8
from collections import Counter, defaultdict
from hashlib import file_digest, sha256
from io import StringIO
from itertools import batched
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

from . import desktop_review, tmc_jobs, tmc_reports
from .hsr_itc_reports import PERIODS
from .hsr_project import load_plan
from .tmc_campaign import rollup
from .tmc_source import NotReady, check, encode


def _csv_chunks(rows):
    """Stream large classified returns and write exactly one Excel-compatible BOM."""
    yield BOM_UTF8
    out = StringIO(newline="")
    writer = csv.writer(out)
    for row in rows:
        writer.writerow(
            [
                "'" + c if isinstance(c, str) and c.lstrip().startswith(("=", "+", "-", "@")) else c
                for c in row
            ]
        )
        if out.tell() >= 256 * 1024:
            yield out.getvalue().encode()
            out.seek(0)
            out.truncate()
    if out.tell():
        yield out.getvalue().encode()


def table(rows):
    return b"".join(_csv_chunks(rows))


def quarters(result):
    yield [
        "Site",
        "TTM reference",
        "Dubai quarter",
        "Coverage",
        "Vehicles",
        "Frozen draft",
        "Competing drafts",
    ]
    for s in result["sites"]:
        for q in s["quarters"]:
            yield [
                s["site"]["id"],
                s["site"]["reference"],
                q["start"],
                q["coverage"],
                q["total"],
                q["job_id"],
                " ".join(q.get("competing_drafts", ())),
            ]


def movements(result):
    yield [
        "Site",
        "TTM reference",
        "Dubai quarter",
        "Route",
        "Approach",
        "Departure",
        "Movement",
        "Vehicle class",
        "Count",
        "Entry gate",
        "Exit gate",
        "Camera",
        "Shift",
        "Frozen draft",
        "Revision",
    ]
    drafts = {d["job_id"]: d for d in result["drafts"]}
    for s in result["sites"]:
        for q in s["quarters"]:
            for m in q["movements"]:
                draft = drafts[q["job_id"]]
                for k, v in m["classes"].items():
                    yield [
                        s["site"]["id"],
                        s["site"]["reference"],
                        q["start"],
                        m["route_id"],
                        m["approach"],
                        m["departure"],
                        m["turn"],
                        k,
                        v,
                        m["origin"],
                        m["destination"],
                        draft["camera_id"],
                        draft["shift"],
                        q["job_id"],
                        draft["revision"],
                    ]


def register(result):
    yield [
        "Site",
        "TTM reference",
        "Section",
        "Area",
        "Survey",
        "Register easting",
        "Register northing",
        "Declared CRS",
        "Camera",
        "Recorded latitude",
        "Recorded longitude",
        "Location evidence",
        "Location issue",
        "Expected quarters",
        "Covered quarters",
        "Independent classified sample",
    ]
    for s in result["sites"]:
        p = s["site"]
        yield [
            p["id"],
            p["reference"],
            p["section"],
            p["area"],
            p["kind"],
            p["easting"],
            p["northing"],
            p.get("crs"),
            s["camera_id"],
            s["latitude"],
            s["longitude"],
            p.get("confirmation"),
            s["location_issue"],
            s["expected_quarters"],
            s["covered_quarters"],
            ("missing" if p["id"] in result["field_evidence_gaps"] else "recorded")
            if s["camera_id"]
            else "unassigned",
        ]


def recordings(inventory, media):
    yield [
        "Site",
        "TTM reference",
        "Camera",
        "Shift",
        "Frozen draft",
        "Revision",
        "Source ID",
        "Session",
        "Epoch",
        "Sequence",
        "Recorded start",
        "Duration (s)",
        "Session frame offset",
        "Frames",
        "SHA-256",
        "Archive member",
    ]
    for identity, c in inventory:
        yield [
            *identity,
            c["session_id"],
            c["epoch"],
            c["seq"],
            c.get("started"),
            c.get("duration"),
            c.get("offset_frames"),
            c["frames"],
            c["sha"],
            f"video/{c['sha']}.mp4" if media else None,
        ]


def raw_events(doc):
    """All decisions, including margins, rejected observations and unresolved evidence."""
    yield [
        "Frozen draft",
        "Session",
        "Observation",
        "Track",
        "Kind",
        "Decision",
        "Reason",
        "Route",
        "Entry gate",
        "Exit gate",
        "Vehicle class",
        "Mapped class",
        "Entry time",
        "Exit time",
        "Entry SHA-256",
        "Entry clip frame (zero based)",
        "Exit SHA-256",
        "Exit clip frame (zero based)",
        "Original route",
        "Original vehicle class",
        "Original entry time",
        "Original exit time",
        "Exit track after recovery",
    ]
    mapping = doc["itc"]["mapping"]
    originals = {e["id"]: e for e in doc["original"]}
    for e in doc["events"]:
        original = originals[e["id"]]
        entry, exit_ = e.get("entry_clip") or {}, e.get("exit_clip") or {}
        yield [
            doc["job_id"],
            e["session_id"],
            e["id"],
            e.get("track_id"),
            e["kind"],
            e.get("decision"),
            e.get("reason"),
            e.get("route_id"),
            e.get("origin"),
            e.get("destination"),
            e.get("vehicle_class"),
            mapping.get(e.get("vehicle_class")),
            e.get("entry_time"),
            e.get("exit_time"),
            entry.get("sha"),
            entry.get("index"),
            exit_.get("sha"),
            exit_.get("index"),
            original.get("route_id"),
            original.get("vehicle_class"),
            original.get("entry_time"),
            original.get("exit_time"),
            (e.get("recovery") or {}).get("exit_track_id"),
        ]


def _hours(result):
    """A peak is one common hour for the whole junction, with the earliest tied start."""
    labels = dict((hour, label) for label, hour in PERIODS)
    for s in result["sites"]:
        p = s["site"]
        for group in batched(s["quarters"], 12):
            first = group[0]["start"]
            prefix = [p["id"], p["reference"], first[:10], labels[int(first[11:13])]]
            for clock in batched(group, 4):
                ok = all(q["coverage"] == "complete" for q in clock)
                yield [*prefix, "Clock hour", clock[0]["start"]], clock if ok else ()
            peak = ()
            if all(q["coverage"] == "complete" for q in group):
                peak = max(
                    (group[i : i + 4] for i in range(9)),
                    key=lambda span: sum(q["total"] for q in span),
                )
            yield [*prefix, "Peak hour", peak[0]["start"] if peak else None], peak


WINDOW_COLUMNS = ["Site", "TTM reference", "Dubai day", "Period", "Window", "Dubai start"]


def site_hours(result):
    yield [*WINDOW_COLUMNS, "Coverage", "Vehicles", "Frozen drafts"]
    for key, span in _hours(result):
        jobs = sorted({q["job_id"] for q in span})
        yield [
            *key,
            "complete" if span else "held",
            sum(q["total"] for q in span) if span else None,
            " ".join(jobs),
        ]


def hourly_movements(result):
    yield [*WINDOW_COLUMNS, "Route", "Approach", "Departure", "Movement", "Vehicle class", "Count"]
    for key, span in _hours(result):
        # Matching layout digests guarantee the same ordered route list throughout a site.
        for routes in zip(*(q["movements"] for q in span), strict=True):
            r = routes[0]
            for vehicle_class in r["classes"]:
                yield [
                    *key,
                    r["route_id"],
                    r["approach"],
                    r["departure"],
                    r["turn"],
                    vehicle_class,
                    sum(m["classes"][vehicle_class] for m in routes),
                ]


def weaving(result):
    """OD by physical arm. A measured zero is distinct from an undefined share."""
    yield [
        "Site",
        "TTM reference",
        "Dubai quarter",
        "Approach",
        "Departure",
        "Vehicles",
        "Approach vehicles",
        "Share of approach (%)",
        "Share status",
        "Frozen draft",
        "Independent vehicles",
    ]
    for s in result["sites"]:
        p = s["site"]
        if p["kind"] != "weaving":
            continue
        for q in s["quarters"]:
            flows = defaultdict(Counter)
            independent = Counter()
            for m in q["movements"]:
                flows[m["approach"]][m["departure"]] += m["total"]
                independent[m["approach"], m["departure"]] += m["independent"]
            for origin, exits in flows.items():
                total = exits.total()
                status = "single exit" if len(exits) < 2 else "zero origin" if not total else "complete"
                for destination, count in exits.items():
                    yield [
                        p["id"],
                        p["reference"],
                        q["start"],
                        origin,
                        destination,
                        count,
                        total,
                        100 * count / total if status == "complete" else None,
                        status,
                        q["job_id"],
                        independent[origin, destination],
                    ]


def package(home, output, ids, media=False):
    home = home.resolve(strict=True)
    output = output.resolve()
    check(
        not output.exists() and not output.is_relative_to(home) and output.suffix.lower() == ".zip",
        "Use a new ZIP file outside the campaign.",
    )
    check(
        len(ids) == len(set(ids)) and all(re.fullmatch("[0-9a-f]{64}", k) for k in ids),
        "Select each full recount ID once.",
    )
    project, config = load_plan(home)
    check(config, "Campaign cameras are missing.")
    with TemporaryDirectory(dir=output.parent) as staging:
        target = Path(staging) / "review.zip"
        members = {}
        clips = {}
        inventory = []
        with ZipFile(target, "x", compression=ZIP_DEFLATED, allowZip64=True) as z:

            def put(name, data):
                z.writestr(name, data)
                members[name] = sha256(data).hexdigest()

            def put_csv(name, rows):
                checksum = sha256()
                with z.open(name, "w", force_zip64=True) as stream:
                    for chunk in _csv_chunks(rows):
                        stream.write(chunk)
                        checksum.update(chunk)
                members[name] = checksum.hexdigest()

            def selected():
                for job in ids:
                    with tmc_jobs.database(home) as db:
                        row = db.execute("SELECT camera,shift,status FROM jobs WHERE id=?", (job,)).fetchone()
                    check(row and row["status"] == "frozen", "Choose frozen drafts only.")
                    camera, shift = row["camera"], row["shift"]
                    try:
                        raw = tmc_jobs.download(home, camera, shift, job, True)
                    except NotReady as error:
                        raise NotReady(
                            f"Camera {camera}, shift {shift}, draft {job}. {error} "
                            "Check the recording or deselect this draft."
                        ) from None
                    doc = json.loads(raw)
                    ctx = doc["context"]
                    check(
                        doc["job_id"] == job and ctx["camera_id"] == camera and ctx["shift_id"] == shift,
                        "The recording does not match the selected draft.",
                    )
                    put(f"recounts/{job}/ledger.json", raw)
                    put_csv(f"recounts/{job}/raw-events.csv", raw_events(doc))
                    put(
                        f"recounts/{job}/draft.xlsx",
                        tmc_reports.workbook(doc["plan"], doc["events"], dict(ctx, itc=doc["itc"])),
                    )
                    reference = (doc["itc"]["site"] or {}).get("reference")
                    identity = (
                        ctx.get("site"),
                        reference,
                        camera,
                        shift,
                        job,
                        doc["revision"],
                        ctx["source_id"],
                    )
                    for c in ctx.get("clips") or []:
                        inventory.append((identity, c))
                        clips[c["sha"]] = (camera, shift, c)
                    yield doc

            result = rollup(project, selected())
            put_csv("site-register.csv", register(result))
            put_csv("recording-index.csv", recordings(inventory, media))
            put_csv("quarter-coverage.csv", quarters(result))
            put_csv("classified-movements.csv", movements(result))
            put_csv("weaving-od.csv", weaving(result))
            put_csv("site-hours.csv", site_hours(result))
            put_csv("hourly-movements.csv", hourly_movements(result))
            put("project.json", project.model_dump_json().encode())
            if media:
                for key, (camera, shift, c) in clips.items():
                    src, frames = desktop_review._verified(home, camera, shift, c["epoch"], c["seq"], key)
                    check(frames == c["frames"], "A recording no longer matches its frame inventory.")
                    path = f"video/{key}.mp4"
                    z.write(src, path, compress_type=ZIP_STORED)
                    members[path] = key
            total_frames = sum(c["frames"] for _, _, c in clips.values())
            evidence = dict(
                count_status=result["status"],
                footage_included=bool(media and clips),
                source_clips=len(clips),
                included_clips=len(clips) if media else 0,
                source_frames=total_frames,
                included_frames=total_frames if media else 0,
            )
            result.update(evidence)
            if not evidence["footage_included"]:
                result["status"] = "held"
                result["blockers"].append(
                    "Original recordings are absent from this ZIP. Include the source videos for review."
                )
            from .tmc_campaign_book import workbook

            put("campaign.xlsx", workbook(project, result))
            put("assessment.json", encode(result).encode())
            manifest = dict(
                status="draft",
                certified=False,
                assessment=result["status"],
                field_evidence_gaps=result["field_evidence_gaps"],
                files=members,
                **evidence,
                notice="Reconcile the original HSR package and field evidence separately. ITC acceptance remains external.",
                notes=[
                    "Quarter counts use Dubai exit times. Held or missing coverage has no return. Explicit zeros are observed.",
                    "Clock hours and peak hours overlap. Filter to a single window type before adding values.",
                    "Raw events include margins, exceptions and rejected observations. Original data and decisions are in each ledger.",
                    "Weaving percentages use physical road arms. A zero origin has no percentage.",
                    "The site register indicates whether an independent classified count sample was recorded. Check the sample and its supporting evidence separately.",
                ],
            )
            z.writestr("manifest.json", encode(manifest))
        with ZipFile(target) as z:
            for name, key in members.items():
                with z.open(name) as f:
                    check(file_digest(f, "sha256").hexdigest() == key, "A packaged file changed.")
        now, cameras = load_plan(home)
        check(
            cameras and now.token(cameras) == project.token(config), "Survey settings changed during export."
        )
        # Publish the verified ZIP without a second full copy of the campaign,
        # preserving exclusive creation even if another export wins the race.
        if os.name == "nt":
            target.rename(output)
        else:
            output.hardlink_to(target)
    return result
