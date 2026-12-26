"""Replay a retained, completed Studio analysis to new draft-only TMC files.

Run with the project backend interpreter. See docs/TMC_STUDIO.md. This
offline adapter verifies the retained receipts and the worker log but has
no durable database review or survey clock authority.
"""

import argparse
from datetime import timedelta
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory, TemporaryFile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend/src")]
from traffic_api import recording_measurements as rm, tmc_engine, tmc_reports
from traffic_api.tmc_geometry import lane_policy
from traffic_api.recording_storage import worker_path, read_worker

POLICY = "studio_recount_v4"
RECEIPTS = ("status", "manifest", "retention-manifest", "worker-ready", "close-receipt", "drain-receipt")


def check(condition, message):
    if not condition:
        raise ValueError(message)


def plan_for(value):
    """Accept either native TMC gate IDs or the Studio measurements schema."""
    if "turns" in value:
        turns = rm.validate_measurement_config(value)["turns"]
        check(turns, "Use a Studio plan with at least one turning route.")
        value = dict(
            kind="turning",
            gates=[
                dict(
                    name=g["key"],
                    arm=g["label"],
                    line=g["start"] + g["end"],
                    enter_direction=g["enter_direction"],
                    role="both",
                )
                for g in turns["approaches"]
            ],
            routes=[
                dict(id=f"R{i:03}", origin=r["from_approach"], destination=r["to_approach"], turn=r["turn"])
                for i, r in enumerate(turns["routes"], 1)
            ],
        )
    plan = tmc_engine.validate_plan(value)
    # A desktop plan's clock declaration cannot certify another recording.
    plan.update(clock_verified=False, clock_offset_ms=0)
    return plan


def _receipts(directory):
    rm._owned_directory(directory)
    documents = {name: rm._receipt(directory / f"{name}.json") for name in RECEIPTS}
    fingerprint = {name: digest for name, (_, digest) in documents.items()}
    status, manifest, retention, ready, close, drain = (documents[k][0] for k in RECEIPTS)
    check(
        status["run_id"] == directory.name
        and fingerprint["manifest"] == status["run_manifest_sha256"]
        and all(status[k] == manifest[k] for k in rm._IDENTITY),
        "Studio run identity mismatch.",
    )
    n = status["accepted_frames"]
    check(
        type(n) is int
        and n > 0
        and status["processed_frames"] == n
        and status["rejected_frames"] == 0
        and status["journal_pending"] == 0
        and status["state"] == "completed"
        and status["drain_state"] == "drained"
        and status["error_code"] is None
        and type(status["persisted_tracks"]) is int
        and 0 <= status["persisted_tracks"] <= rm._MAX_SOURCE_TRACKS,
        "Select a completed, fully drained run with no missing frames.",
    )
    check(
        close["completed"] is True
        and close["worker_alive"] is False
        and close["ingress_pending"] == 0
        and close["error"] is None
        and close["session_close"]["session_id"] == status["session_id"]
        and drain["state"] == "drained"
        and drain["last_observed_backlog"] == 0,
        "Close and drain receipts do not match this session.",
    )
    check(
        ready["type"] == "ready"
        and ready["session_id"] == status["session_id"]
        and ready["time_provenance"]["mode"] == "source_pts",
        "Missing source time provenance.",
    )
    rm._verify_worker_execution(manifest, status, manifest, ready)
    retained = status["retention"]
    check(
        all(
            re.fullmatch("[a-f0-9]{64}", status.get(k) or "")
            for k in ("input_sha256", "worker_trace_sha256", "model_sha256", "config_sha256")
        ),
        "Retained media, model, configuration and worker trace hashes are required.",
    )
    check(
        retained["manifest_sha256"] == fingerprint["retention-manifest"]
        and retained["sha256"] == retention["input_sha256"] == status["input_sha256"]
        and retained["bytes"] == retention["bytes"] > 0
        and retention["run_id"] == status["run_id"]
        and retention["input_id"] == status["input_id"]
        and retention["retained_file"] == "retained-input.mp4",
        "Retained input manifest mismatch.",
    )
    return status, ready, fingerprint


def _project(directory, status, ready, stream, field=None):
    """Use Studio's native PTS and observation validators and spool only compact motor observations."""
    base = Fraction(status["time_base_num"], status["time_base_den"])
    origin = rm._instant(status["origin"])
    check(base > 0 and origin == rm._instant(status["observed_start"]), "Invalid Studio origin or time base.")
    evidence, ended, hasher = {}, set(), sha256()
    trace = worker_path(directory)
    signature = rm._file_identity(trace)
    with read_worker(trace) as f:
        handle = rm._handle_signature(f, signature)
        header = f.readline(rm._MAX_LINE + 1)
        check(
            len(header) <= rm._MAX_LINE and header.endswith(b"\n") and rm._read_json(header) == ready,
            "Worker header mismatch.",
        )
        hasher.update(header)
        prior, settings, decoded = -1, None, 0
        for frame in range(1, status["accepted_frames"] + 1):
            data = f.readline(rm._MAX_LINE + 1)
            check(len(data) <= rm._MAX_LINE and data.endswith(b"\n"), "Truncated or oversized Studio frame.")
            hasher.update(data)
            row = rm._read_json(data)
            props = (
                row["width"],
                row["height"],
                *(row["tracking"][k] for k in ("algorithm", "min_hits", "max_lost_seconds")),
            )
            now = row.get("source_frames_decoded", frame)
            check(
                row["type"] == "frame"
                and type(row["frame_id"]) is int
                and row["frame_id"] == frame
                and row["session_id"] == status["session_id"]
                and row.get("frames_replaced", 0) == 0
                and all(type(n) is int and 0 < n <= 16384 for n in props[:2])
                and (settings is None or props == settings)
                and type(now) is int
                and max(decoded, frame) <= now <= status["accepted_frames"],
                "Invalid Studio frame sequence.",
            )
            pts, us = rm._frame_clock(row, status, base, origin)
            check(
                0 < us - prior <= 500_000 and (frame != 1 or (us == 0 and pts == status["first_pts"])),
                "Gap or rollback in Studio presentation timestamps.",
            )
            prior, settings, decoded = us, props, now
            _, boxes = rm._project_frame(
                row,
                frame_id=frame,
                elapsed_us=us,
                origin=origin,
                prefix=status["session_id"] + ":",
                ended_ids=ended,
                evidence=evidence,
            )
            if field is not None:
                field.observe(frame, us, boxes)
            for tid, label, box, confirmed, observed in boxes:
                if observed and label in rm.passage_engine.VEHICLE_LABELS:
                    stream.write(rm._canonical([frame, us, tid, box, confirmed]) + b"\n")
        check(
            not f.read(1) and rm._handle_signature(f, signature) == handle,
            "Studio trace contains extra frames or changed during replay.",
        )
    check(
        rm._file_identity(trace) == signature and hasher.hexdigest() == status["worker_trace_sha256"],
        "Worker trace digest mismatch.",
    )
    check(
        prior == rm._microseconds(rm._instant(status["observed_end"]) - origin)
        and len(evidence) == status["persisted_tracks"],
        "Terminal frame time or track population mismatch.",
    )
    stream.seek(0)
    return evidence, prior, signature


def _write(path, doc):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, indent=2, allow_nan=False)
        f.write("\n")


def run(
    directory, plan_path, output, *, sensitivity=False, reference=None, tolerance_ms=None, field_evidence=None
):
    directory = Path(directory).absolute()
    output = Path(output).absolute()
    check(not output.exists() and not output.is_symlink(), "Choose a new output directory.")
    check(not output.resolve().is_relative_to(directory.resolve()), "Save drafts outside the retained input.")
    check((reference is None) == (tolerance_ms is None), "Supply both reference and tolerance, or neither.")
    plan = plan_for(rm._read_json(Path(plan_path).read_bytes()))
    status, ready, receipts = _receipts(directory)
    media = directory / "retained-input.mp4"
    signature = rm._file_identity(media)
    check(
        signature[2] == status["retention"]["bytes"]
        and rm._hash_file(media, signature, None) == status["input_sha256"],
        "Retained input digest mismatch.",
    )
    field = None
    if field_evidence is not None:
        from traffic_api.tmc_studio_evidence import StudioEvidence

        field = StudioEvidence(field_evidence, status)
        check(
            not output.resolve().is_relative_to(field.directory.resolve()),
            "Save drafts outside field evidence.",
        )
    with TemporaryFile("w+b") as stream:
        evidence, last_us, trace_signature = _project(directory, status, ready, stream, field)
        items = (row for row in map(json.loads, stream) if row[2] in evidence)
        result = tmc_engine.recount(plan, items, sensitivity=sensitivity)
    sid = status["session_id"]
    source = dict(
        run_id=status["run_id"],
        session_id=sid,
        input_sha256=status["input_sha256"],
        worker_trace_sha256=status["worker_trace_sha256"],
        model_sha256=status["model_sha256"],
        config_sha256=status["config_sha256"],
        receipt_sha256=receipts,
        frames=status["accepted_frames"],
        tracks_all_labels=len(evidence),
        last_elapsed_us=last_us,
    )
    if field is not None:
        source["field_evidence"] = field.source
        field.classify(result["events"])
        result["quality"]["class_proposals"] = sum("class_proposal" in e for e in result["events"])
    source.update(lane_policy(plan))
    job = rm._digest([source, plan, POLICY, sensitivity])
    start = rm._instant(status["origin"])
    context = dict(
        camera_id=status["camera_id"],
        job_id=job,
        shift_id=status["run_id"],
        source_id=rm._digest(source),
        start=start.isoformat(),
        end=(start + timedelta(microseconds=last_us + 1)).isoformat(),
        revision=0,
        frozen=False,
        continuous=True,
        clock_verified=False,
        duration_us=last_us + 1,
        sessions=[sid],
        session_starts={sid: start.isoformat()},
        session_durations_us={sid: last_us},
        evidence_note="Studio offline draft. No durable track reconciliation or reviewed vehicle classes.",
    )
    if field is not None:
        context["evidence_note"] = (
            "Studio offline draft. Same-clip field classifications are unreviewed machine proposals."
        )
    for e in result["events"]:
        e.update(
            id=rm._digest([job, sid, e["track_id"], e["ordinal"]]),
            session_id=sid,
            vehicle_class=e.get("class_proposal", "UNKNOWN"),
            entry_time=None,
            exit_time=None,
            decision="pending",
            reviewer=None,
            note="",
        )
    if reference is not None:
        observed = rm._read_json(Path(reference).read_bytes())
        context["validation"] = tmc_reports.score(plan, result["events"], context, observed, tolerance_ms)
    summary = tmc_reports.summary(plan, result["events"], context)
    book = tmc_reports.workbook(plan, result["events"], context)
    metrics = dict(
        policy=POLICY,
        draft=True,
        sensitivity=sensitivity,
        source=source,
        context=context,
        plan=plan,
        quality=result["quality"],
        summary=summary,
    )
    check(
        _receipts(directory)[2] == receipts
        and rm._file_identity(media) == signature
        and rm._file_identity(worker_path(directory)) == trace_signature,
        "Studio evidence changed during replay.",
    )
    if field is not None:
        field.recheck()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as work:
        folder = Path(work) / "draft"
        folder.mkdir()
        _write(folder / "metrics.json", metrics)
        _write(
            folder / "ledger.json", dict(metrics, events=result["events"], suggestions=result["suggestions"])
        )
        (folder / "tmc-draft.xlsx").write_bytes(book)
        folder.rename(output)
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, type=Path, help="Retained completed Studio run directory")
    parser.add_argument("--plan", required=True, type=Path, help="Studio measurements or TMC plan JSON")
    parser.add_argument("--output", required=True, type=Path, help="New folder outside the source run")
    parser.add_argument("--sensitivity", action="store_true", help="Compare both 1 percent gate shifts")
    parser.add_argument(
        "--field-evidence", type=Path, help="Optional single-clip dense_precision field result directory"
    )
    parser.add_argument("--reference", type=Path, help="Full independent observer journey array")
    parser.add_argument(
        "--fully-reviewed", action="store_true", help="Attest to complete independent coverage"
    )
    parser.add_argument("--tolerance-ms", type=int, help="Observer timing tolerance at both gates")
    args = parser.parse_args()
    if args.fully_reviewed != (args.reference is not None):
        parser.error("Independent scoring requires both --reference and --fully-reviewed.")
    try:
        result = run(
            args.run,
            args.plan,
            args.output,
            sensitivity=args.sensitivity,
            field_evidence=args.field_evidence,
            reference=args.reference,
            tolerance_ms=args.tolerance_ms,
        )
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(draft=True, output=str(args.output), quality=result["quality"])))


if __name__ == "__main__":
    main()
