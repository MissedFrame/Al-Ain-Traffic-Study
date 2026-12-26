"""Run automatic local recording analysis in the OpenVINO environment.

A plan is a JSON array of objects with video, line and optional mode. Video
paths can be absolute or relative to the plan. Use a new private output folder.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vision")]

from backend.src.traffic_api.field_recording import ready, review_batch, scene_for
from study_classification.live_uvh_lock import gpu_reservation
from vision.field_recording import analyze_primary, reviewed_result, write_json
from vision.field_worker import load_engine, local_segment


def schedule(plan, output):
    items = json.loads(plan.read_text(encoding="utf-8-sig"))
    if not isinstance(items, list) or not items:
        raise ValueError("Supply at least one recording")
    jobs = []
    for n, item in enumerate(items, 1):
        mode = item.get("mode", "standard")
        line = item["line"]
        video = local_segment(str((plan.parent / item["video"]).absolute()))
        jobs.append(dict(video=str(video), folder=str(output / str(n)), mode=mode,
                         scene=scene_for(mode, line), line=line))
    return jobs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true", help="Validate profiles and file paths only")
    args = parser.parse_args()
    output = args.output.absolute()
    jobs = schedule(args.plan.absolute(), output)
    if args.dry_run:
        print(json.dumps(jobs, indent=2))
        return
    if not ready(overhead=any(j["scene"] == "overhead_consensus" for j in jobs)):
        parser.error("Install the automatic review runtime and weights in docs/FIELD_WHEEL_BODY.md")
    output.mkdir(parents=True, exist_ok=False)
    start = perf_counter()
    with closing(load_engine()) as engine:
        for job in jobs:
            folder = Path(job["folder"])
            result = analyze_primary(engine, job["video"], job["line"], job["scene"], folder)
            print(folder.name, "first pass", result["crossing_counts"], round(result["seconds"], 2), "s", flush=True)
    baseline = perf_counter() - start
    with gpu_reservation(ROOT):
        review_batch(jobs)
    analyzed = perf_counter() - start
    rows = []
    for job in jobs:
        folder = Path(job["folder"])
        result = reviewed_result(folder)
        write_json(folder / "result.json", result)
        meta = result["automatic_review"]
        rows.append(dict(recording=folder.name, mode=job["mode"], frames=result["frames"],
                         primary_seconds=meta["primary_seconds"], review_seconds=meta["review_seconds"],
                         primary=meta["primary_crossing_counts"], reviewed=result["crossing_counts"]))
        print(folder.name, "reviewed", result["crossing_counts"], round(result["seconds"], 2), "s")
    write_json(output / "summary.json", dict(recordings=rows, baseline_seconds=baseline,
                                            analysis_seconds=analyzed, total_seconds=perf_counter() - start))


if __name__ == "__main__":
    main()
