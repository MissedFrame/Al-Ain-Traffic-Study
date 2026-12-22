"""Short mixed-view live workload. Independent of the day-long capture-only observation."""
from contextlib import ExitStack
import runpy
import sys
from uuid import uuid4

from simulation_endurance import ROOT, PILOTS, INPUTS, awake, prepare, read, write, require_local


def main():
    from desktop_validation import running
    from traffic_api.desktop_endurance import pilot
    from verify_simulated_archive import inspect
    source = runpy.run_path(str(ROOT / "scripts/field-pilot.py"))
    args = source["parse_args"](["--desktop", "--levels", "8", "--analysis", "--width", "1920",
                                "--segment-seconds", "5", "--seconds", "24", "--drain", "2400"])
    require_local(INPUTS)
    home = require_local(PILOTS / str(uuid4()))
    home.mkdir(parents=True)
    print("Benchmark", home, flush=True)
    with awake(), ExitStack() as stack:
        sources = source["Sources"](home, 8, 1920, 1, normalized=True)
        stack.callback(sources.close)
        path = home / "cameras.json"
        config = read(path)
        prepare(home, config, INPUTS, args.seconds)
        config.update(defer_analysis_during_capture=False, segment_seconds=args.segment_seconds, shift_hours=1)
        for camera in config["cameras"]:
            if camera["camera_id"] in {"cam04", "cam08"}:
                camera["scene_profile"] = "overhead"
        write(path, config)
        sources.start()
        with running(home) as (client, _):
            source["check"](client, sources, args)
    report = runpy.run_path(str(ROOT / "scripts/field-verify.py"))["verify"](home)
    write(home / "verified.json", report)
    sys.path.append(str(ROOT / "vision-openvino/.venv/Lib/site-packages"))
    media = {s["id"]:inspect(home, s["id"], s) for s in read(home / "sources.json")}
    write(home / "media.json", media)
    if not all(v["passed"] for v in media.values()):
        raise RuntimeError("Picture continuity check failed")
    write(home / "picture-parity.json", {cid:r["frames"] for cid,r in media.items()})
    result = pilot(home)
    write(home / "live.json", result)
    print({key:result[key] for key in ("frames","drain_seconds","aggregate_fps","required_fps",
          "analysis_complete","capture_passed","live_analysis_passed")}, flush=True)


if __name__ == "__main__":
    main()
