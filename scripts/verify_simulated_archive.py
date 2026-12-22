"""Stream SHA-256 and H.264 picture checks after a closed loopback run. Bounded memory per clip."""
from contextlib import closing
import hashlib
import io
import sqlite3
import sys
import time
from pathlib import Path
from uuid import UUID

from simulation_endurance import CAMERAS, ROOT, REPORTS, PILOTS, read, write, require_local


def picture_hash(raw, width):
    start = 0
    data = bytearray()
    while start < len(raw):
        if start + width > len(raw):
            raise ValueError("Truncated NAL length")
        n = int.from_bytes(raw[start:start+width], "big")
        start += width
        if not n or start + n > len(raw):
            raise ValueError("Damaged NAL")
        if 1 <= raw[start] & 31 <= 5:
            data.extend(n.to_bytes(4, "big"))
            data.extend(raw[start:start+n])
        start += n
    return hashlib.sha256(data).digest() if data else None


def payload(path, expected):
    import av
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("SHA-256 mismatch")
    with av.open(io.BytesIO(data)) as f:
        stream = f.streams.video[0]
        cs = stream.codec_context
        if (cs.name, cs.width, cs.height) != ("h264", 1920, 1080):
            raise ValueError("Wrong format")
        extra = cs.extradata
        if len(extra) < 5 or extra[0] != 1:
            raise ValueError("Expected AVC configuration in MP4")
        width = (extra[4] & 3) + 1
        pictures, pts = [], []
        for packet in f.demux(stream):
            if not packet.size:
                continue
            if packet.is_corrupt:
                raise ValueError("Corrupt picture")
            digest = picture_hash(bytes(packet), width)
            if digest:
                pictures.append(digest)
                pts.append(round(float(packet.pts * packet.time_base) * 1_000_000))
        if not pictures:
            raise ValueError("Empty clip")
        return pictures, pts


class CyclicMatch:
    """Allow any starting position. Keep every viable alignment across clip boundaries."""
    def __init__(self, original):
        if not original:
            raise ValueError("Missing reference")
        self.original = original
        self.positions = None
        self.count = 0
        self.first_mismatch = None

    def add(self, pictures):
        n = len(self.original)
        for digest in pictures:
            if self.positions is None:
                self.positions = [i for i, p in enumerate(self.original) if p == digest]
            self.positions = [(i + 1) % n for i in self.positions if self.original[i] == digest]
            if not self.positions and self.first_mismatch is None:
                self.first_mismatch = self.count
            self.count += 1


def inspect(home, cid, source):
    from traffic_api.field_media_archive import iter_segments, iter_gaps
    directory = home / "recordings" / cid
    ref, _ = payload(home / f"source-{cid[-2:]}-main.mp4", source["main"]["sha256"])
    match = CyclicMatch(ref)
    seconds = size = bad_steps = segments = 0
    errors = []
    for item in iter_segments(directory):
        segments += 1
        path = Path(item["path"])
        if not path.resolve().is_relative_to(directory):
            raise ValueError("Unexpected media location")
        try:
            pictures, pts = payload(path, item["sha256"])
            match.add(pictures)
            bad_steps += sum(not 0 < b-a <= 60100 for a,b in zip(pts,pts[1:]))
            if abs(len(pictures) - item["duration_seconds"] * 25) > 1.1:
                raise ValueError("Frame count disagrees with duration")
            seconds += item["duration_seconds"]
            size += path.stat().st_size
        except (OSError, ValueError, TypeError, IndexError) as exc:
            errors.append({"sequence": item["sequence"], "error": str(exc)[:120]})
    with closing(sqlite3.connect((home / "field.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        count, disc, timing = db.execute(
            "SELECT count(*),coalesce(sum(discontinuity),0),coalesce(sum(source_pts_discontinuity),0)"
            " FROM segments WHERE camera=?", (cid,)).fetchone()
    gaps = sum(1 for _ in iter_gaps(directory))
    passed = bool(segments and count == segments and match.positions and
                  not (gaps or disc or timing or bad_steps or errors))
    return dict(segments=segments, frames=match.count, seconds=round(seconds,4), bytes=size,
                ordered_payload_match=bool(match.positions), first_mismatch=match.first_mismatch,
                catalog_segments=count, discontinuities=disc, pts_discontinuities=timing, gaps=gaps,
                bad_steps=bad_steps, errors=errors, passed=passed)


def main(run_id):
    if str(UUID(run_id)) != run_id:
        raise ValueError("Invalid identifier")
    sys.path.extend([str(ROOT / "backend/.venv/Lib/site-packages"), str(ROOT / "backend/src")])
    home, folder = require_local(PILOTS / run_id), require_local(REPORTS / run_id)
    sources = read(home / "sources.json")
    started = time.monotonic()
    rows = {}
    for cid, source in zip(CAMERAS, sources, strict=True):
        if source["id"] != cid:
            raise ValueError("Mismatched identifier")
        rows[cid] = inspect(home, cid, source)
        print(cid, rows[cid]["frames"], rows[cid]["passed"], flush=True)
        write(folder / "media-progress.json", rows)
    totals = {key: sum(row[key] for row in rows.values()) for key in
              ("segments","frames","bytes","gaps","bad_steps","discontinuities","pts_discontinuities")}
    write(folder / "media.json", dict(run_id=run_id, cameras=rows, totals=totals,
          passed=all(row["passed"] for row in rows.values()), verification_seconds=time.monotonic()-started,
          scope="Sealed bytes, packet timing and cyclic picture order. A whole omitted loop needs the separate clock and duration checks."))


if __name__ == "__main__":
    main(sys.argv[1])
