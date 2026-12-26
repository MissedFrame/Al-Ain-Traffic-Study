"""Extract confirmed UVH tracks from a local MP4 or the saved demo videos.

Run with scripts/run-python.py --venv vision-openvino/.venv -- scripts/itc-video-tracks.py
Use --video FILE --output NEWFOLDER for a single clip of at most 180 seconds.
Use --infer-only to cache raw evidence or --crops-only to extract it without a GPU.
Retain evidence/ and tracks/ together. No images or metadata are uploaded.
"""

import argparse
from collections import defaultdict
from contextlib import closing, ExitStack
from hashlib import file_digest
import json
from math import ceil, floor, isfinite, sqrt
from pathlib import Path
import re
import sys
from time import perf_counter
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vision")]
LINE = [0.03, 0.5, 0.97, 0.5]
MAX_SECONDS = 180
CAMERAS = ("cam06", "cam07", "cam02", "cam01", "cam05", "cam03", "cam04", "cam08",
           "cam09", "cam10", "road")


def digest(path):
    with path.open("rb") as data:
        return file_digest(data, "sha256").hexdigest()


def publish(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix("." + uuid4().hex + ".tmp")
    temp.write_text(json.dumps(data, allow_nan=False, separators=(",", ":")), encoding="utf-8")
    temp.replace(path)


def demos():
    folder = ROOT / "output/hsr-youtube-ten"
    files = {r["camera"]: (folder / f"source-{i:02}-main.mp4", r["main"]["sha256"])
             for i, r in enumerate(json.loads((folder / "sources.json").read_bytes()), 1)}
    files["road"] = (ROOT / "output/vision/road-traffic-demo/road-traffic-demo-first-90-seconds.mp4", None)
    return files


def describe(path, expected):
    import av
    from vision.field_worker import local_segment

    media = local_segment(str(path))
    sha = digest(media)
    if expected and expected != sha:
        raise ValueError(f"Source checksum mismatch for {path.name}")
    with av.open(str(media), options={"protocol_whitelist": "file", "enable_drefs": "0"}) as reader:
        if not reader.streams.video:
            raise ValueError("Choose an MP4 containing a video stream")
        stream = reader.streams.video[0]
        if not stream.duration or not stream.time_base or not stream.width or not stream.height:
            raise ValueError("A complete source with known video time and dimensions is required")
        duration = float(stream.duration * stream.time_base)
        if not isfinite(duration) or not 0 < duration <= MAX_SECONDS:
            raise ValueError(f"Supply an uninterrupted MP4 up to {MAX_SECONDS} seconds long")
        return dict(source=media.name, sha256=sha, width=stream.width, height=stream.height,
                    duration_seconds=duration, source_frames=stream.frames)


def infer(engine, camera, path, info, destination, line):
    print(f"Starting {camera} {path.name}", flush=True)
    start = perf_counter()
    raw = engine.process(dict(camera_id=camera, epoch=info["sha256"], sequence=0, path=str(path),
                              duration_seconds=info["duration_seconds"], sha256=info["sha256"], line=line))
    engine.cameras.pop(camera)
    if info["source_frames"] and info["source_frames"] != raw["frames"]:
        raise ValueError("Incomplete source replay")
    if "frame_geometry" not in raw:
        raise ValueError("Source geometry unavailable. Use a shorter clip.")
    publish(destination, dict(**info, line=line, result=raw))
    print(f'{camera} · {raw["frames"]} frames · {raw["tracks"]} tracks · {raw["crossings"]} crossings · '
          f'{perf_counter()-start:.1f}s', flush=True)


def select_views(views):
    """Prefer larger, unobstructed images and separate their capture times."""
    ranked = sorted(views, key=lambda v: (-v["quality"], v["frame"]))
    selected = []
    if not ranked:
        return selected
    span = views[-1]["elapsed_us"] - views[0]["elapsed_us"]
    # Give a long track time to change pose, without losing useful short tracks.
    gap = min(320_000, max(40_000, span // 4))
    for separation in (gap, max(40_000, gap // 2), 40_000):
        for view in ranked:
            if view["quality"] < ranked[0]["quality"] * 0.4 and len(selected) >= 3:
                break
            if all(abs(view["elapsed_us"] - prev["elapsed_us"]) >= separation for prev in selected):
                selected.append(view)
            if len(selected) >= 5:
                break
        if len(selected) >= 3:
            break
    return sorted(selected, key=lambda v: v["frame"])


def observed(geometry, width, height, prefer_side):
    from vision.field_geometry import iter_geometry

    by_track = defaultdict(list)
    for frame, elapsed, boxes in iter_geometry(geometry):
        for tid, left, top, right, bottom in boxes:
            w, h = right - left, bottom - top
            x, y = w * width, h * height
            padding = 0.08
            bounds = [max(0, floor(left * width - padding * x)),
                      max(0, floor(top * height - padding * y)),
                      min(width, ceil(right * width + padding * x)),
                      min(height, ceil(bottom * height + padding * y))]
            overlap = 0.0
            for other, a, b, c, d in boxes:
                if tid != other and a < right and c > left and b < bottom and d > top:
                    area = (min(right, c) - max(left, a)) * (min(bottom, d) - max(top, b))
                    overlap = max(overlap, area / (w * h))
            boundary = min(left, top, 1-right, 1-bottom) < 0.005
            quality = sqrt(x*y) * (1 - 0.9*overlap) * (0.45 if boundary else 1)
            # Width helps choose a view. It cannot establish type or axle count.
            if prefer_side and not boundary and overlap < 0.25:
                quality *= 1 + 0.25 * min(1, max(0, x/y - 1.25))
            by_track[tid].append(dict(frame=frame, elapsed_us=elapsed, box=[left, top, right, bottom],
                                      bounds_px=bounds, width_px=bounds[2]-bounds[0],
                                      height_px=bounds[3]-bounds[1], boundary=boundary,
                                      overlap_fraction=round(overlap, 6), quality=round(quality, 6)))
    return by_track


def extract(camera, path, info, evidence, out, line, prefer_side):
    import av
    from PIL import Image

    result = evidence["result"]
    if (any(evidence[k] != v for k, v in info.items()) or result["camera_id"] != camera
            or result["epoch"] != info["sha256"] or evidence["line"] != line):
        raise ValueError("Recording or analysis identity changed")
    observations = observed(result["frame_geometry"], info["width"], info["height"], prefer_side)
    crossing = defaultdict(list)
    for event in result["events"]:
        crossing[event["track_id"]].append(event)
    rows, wanted = [], defaultdict(list)
    (out / "crops" / camera).mkdir(exist_ok=True, parents=True)
    for track in sorted(result["tracks_detail"], key=lambda t: t["track_id"]):
        tid = track["track_id"]
        name = f"{camera}-{tid:03d}"
        views = select_views(observations[tid])
        if not views or len(crossing[tid]) != track["crossings"]:
            raise ValueError("Missing observations or crossing mismatch")
        for view in views:
            view["path"] = f'crops/{camera}/{name}-{view["frame"]:06d}.jpg'
            wanted[view["frame"]].append(view)
        rows.append(dict(id=name, camera=camera, track_id=tid, frames=len(observations[tid]),
                         crossed=bool(crossing[tid]), crossings=len(crossing[tid]),
                         events=crossing[tid], itc_auto=track["itc_auto"], itc_reason=track["itc_reason"],
                         native_votes=json.loads(track["native_votes"]), native_label=track["native_label"],
                         label=track["label"], study_class=track["study_class"],
                         supporting_views=track["supporting_views"], views=views))
    if len(rows) != result["tracks"] or sum(t["crossings"] for t in rows) != result["crossings"]:
        raise ValueError("Source counts disagree with track records")
    with av.open(str(path), options={"protocol_whitelist": "file", "enable_drefs": "0"}) as reader:
        stream = reader.streams.video[0]
        first_pts, fid = None, 0
        for fid, source in enumerate(reader.decode(stream), 1):
            if (source.pts is None or (source.width, source.height) != (info["width"], info["height"])):
                raise ValueError("Changed frame dimensions or missing timing")
            if first_pts is None:
                first_pts = source.pts
            if fid not in wanted:
                continue
            elapsed = round((source.pts - first_pts) * source.time_base * 1_000_000)
            pixels = source.to_ndarray(format="rgb24")
            for view in wanted.pop(fid):
                if abs(view["elapsed_us"] - elapsed) > 1:
                    raise ValueError("Frame clock mismatch")
                view.update(pts=source.pts, time_base=str(source.time_base))
                l, t, r, b = view["bounds_px"]
                target = out / view["path"]
                with Image.fromarray(pixels[t:b, l:r]) as image:
                    image.save(target, quality=96, subsampling=0)
                view["sha256"] = digest(target)
    if wanted or fid != result["frames"] or digest(path) != info["sha256"]:
        raise ValueError("Incomplete extraction or changed source")
    publish_quality(camera, result, out)
    publish(out / "tracks" / (camera + ".json"), rows)
    print(f'{camera} · saved {len(rows)} tracks · {sum(r["crossed"] for r in rows)} crossing tracks · '
          f'{sum(len(r["views"]) for r in rows)} crops', flush=True)


def publish_quality(camera, result, out):
    from study_classification.itc_integrity import integrity_flags

    if camera != result["camera_id"]:
        raise ValueError("Camera does not match analysis")
    flags = integrity_flags(result)
    publish(out / "quality" / (camera + ".json"),
            {f"{camera}-{tid:03d}": issues for tid, issues in flags.items()})


def parse_args(argv=None):
    from backend.src.traffic_api.field_movements import counting_line

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="New output folder. Use the same one for --crops-only.")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--camera", action="append", choices=CAMERAS, help="Repeat for selected built-in demos.")
    sources.add_argument("--video", type=Path, help="Local MP4, up to 180 seconds.")
    parser.add_argument("--source-id", help="Short identifier for this local video. Defaults to video.")
    parser.add_argument("--line", type=float, nargs=4, default=LINE, metavar=("X1", "Y1", "X2", "Y2"),
                        help="Normalized line coordinates. Default is a horizontal line across the middle.")
    parser.add_argument("--prefer-side", action="store_true", help="Prefer clear, wide views for axle review.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--infer-only", action="store_true")
    mode.add_argument("--crops-only", action="store_true")
    args = parser.parse_args(argv)
    if args.camera and len(set(args.camera)) != len(args.camera):
        parser.error("Choose each demo camera once")
    try:
        counting_line(args.line)
    except ValueError as exc:
        parser.error(str(exc))
    if args.video and args.output is None:
        parser.error("Supply --output NEWFOLDER for a local MP4")
    if args.source_id is not None and (not args.video
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", args.source_id)
            or re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9]", args.source_id, re.IGNORECASE)):
        parser.error("Use --source-id with --video and a short letter-led identifier")
    args.output = (args.output or ROOT / "output/itc-ai").absolute()
    if args.video and not args.crops_only and args.output.exists():
        parser.error("Use a new output directory for --video")
    if args.crops_only and not (args.output / "evidence").is_dir():
        parser.error("Use the output directory containing the saved evidence")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.video:
        cameras = (args.source_id or "video",)
        sources = {cameras[0]: (args.video.absolute(), None)}
    else:
        sources = demos()
        cameras = args.camera or CAMERAS
    out = args.output
    for camera in cameras:
        if ((out / "tracks" / (camera + ".json")).exists()
                or (not args.crops_only and (out / "evidence" / (camera + ".json")).exists())):
            raise ValueError(f"An extraction already exists for {camera}. Choose a new output folder.")
    from vision.field_worker import load_engine
    with ExitStack() as stack:
        engine = None
        for camera in cameras:
            path, expected = sources[camera]
            info = describe(path, expected)
            location = out / "evidence" / (camera + ".json")
            if not args.crops_only:
                if engine is None:
                    engine = stack.enter_context(closing(load_engine()))
                infer(engine, camera, path, info, location, args.line)
                if camera == cameras[-1]:
                    stack.close()  # release the shared CUDA worker before the last CPU decode
            if not args.infer_only:
                extract(camera, path, info, json.loads(location.read_bytes()), out, args.line, args.prefer_side)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        raise SystemExit(f"Unable to extract tracks. {error}") from error
