"""Version 1 field geometry, with no image, ML or database dependencies.

Each frame stores <QH session microseconds and count, then <IIIII rows for
local track ID and normalized xyxy in millionths. Frames start at first_frame
and advance by one even when the observation count is zero. The payload is
one zlib stream in standard base64. Class decisions remain in the track log.
"""

from base64 import b64decode, b64encode
from struct import Struct
import zlib


_FRAME = Struct("<QH")
_BOX = Struct("<IIIII")
_SCALE = 1_000_000
_MAX_SAFE = (1 << 53) - 1
MAX_RAW_BYTES = 64 * 1024**2
MAX_ENCODED_BYTES = 8 * 1024**2


class FrameGeometry:
    """Segment-local capture. Discard the whole optional layer on size overflow."""

    def __init__(self, first_frame):
        self.first_frame = first_frame
        self.frames = self.observations = 0
        self.raw = bytearray()

    def append(self, elapsed_us, observations):
        if self.raw is None:
            return
        count = len(observations)
        if count > 65535 or len(self.raw) + _FRAME.size + count * _BOX.size > MAX_RAW_BYTES:
            self.raw = None
            return
        self.raw.extend(_FRAME.pack(elapsed_us, count))
        seen = set()
        for tid, box in observations:
            left, top, right, bottom = (round(v * _SCALE) for v in box)
            if not (0 < tid <= 0xFFFFFFFF and tid not in seen
                    and 0 <= left < right <= _SCALE and 0 <= top < bottom <= _SCALE):
                raise ValueError("Invalid confirmed track geometry")
            seen.add(tid)
            self.raw.extend(_BOX.pack(tid, left, top, right, bottom))
        self.frames += 1
        self.observations += count

    def export(self):
        if self.raw is not None and self.frames:
            compressed = zlib.compress(self.raw, level=1)
            if len(compressed) <= MAX_ENCODED_BYTES // 4 * 3:
                return {"frame_geometry": dict(
                    version=1, encoding="zlib-base64", first_frame=self.first_frame, frames=self.frames,
                    observations=self.observations, data=b64encode(compressed).decode("ascii"),
                )}
        return {"frame_geometry_error": "size_limit" if self.raw is None or self.frames else "empty"}


def iter_geometry(payload):
    """Yield (session_frame, session_elapsed_us, [(local_id, x1, y1, x2, y2), ...]).

    Exhaust the iterator to validate all records before publishing the segment.
    """
    if not isinstance(payload, dict) or set(payload) != {
        "version", "encoding", "first_frame", "frames", "observations", "data"
    }:
        raise ValueError("Invalid field geometry envelope")
    first, frames, observations = payload["first_frame"], payload["frames"], payload["observations"]
    data = payload["data"]
    if (
        any(type(v) is not int for v in (payload["version"], first, frames, observations))
        or payload["version"] != 1 or payload["encoding"] != "zlib-base64"
        or first < 1 or frames < 1 or first + frames - 1 > _MAX_SAFE or observations < 0
        or not isinstance(data, str) or not 0 < len(data) <= MAX_ENCODED_BYTES
    ):
        raise ValueError("Invalid field geometry metadata")
    size = frames * _FRAME.size + observations * _BOX.size
    if size > MAX_RAW_BYTES:
        raise ValueError("Oversized field geometry")
    try:
        compressed = b64decode(data, validate=True)
        stream = zlib.decompressobj()
        raw = stream.decompress(compressed, size + 1)
    except (ValueError, zlib.error) as exc:
        raise ValueError("Corrupt field geometry") from exc
    if len(raw) != size or not stream.eof or stream.unused_data or stream.unconsumed_tail:
        raise ValueError("Truncated or excessive field geometry")
    previous, offset = -1, 0
    for fid in range(first, first + frames):
        if offset + _FRAME.size > size:
            raise ValueError("Missing field geometry frame")
        elapsed, count = _FRAME.unpack_from(raw, offset)
        offset += _FRAME.size
        if not previous < elapsed <= _MAX_SAFE or offset + count * _BOX.size > size:
            raise ValueError("Invalid field geometry time or count")
        previous = elapsed
        boxes, seen = [], set()
        for _ in range(count):
            tid, left, top, right, bottom = _BOX.unpack_from(raw, offset)
            offset += _BOX.size
            if not (tid and tid not in seen and 0 <= left < right <= _SCALE and 0 <= top < bottom <= _SCALE):
                raise ValueError("Invalid field geometry observation")
            seen.add(tid)
            boxes.append((tid, left / _SCALE, top / _SCALE, right / _SCALE, bottom / _SCALE))
        yield fid, elapsed, boxes
    if offset != size:
        raise ValueError("Unexpected field geometry observations")
