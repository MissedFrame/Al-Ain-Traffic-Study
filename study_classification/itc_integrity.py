"""Advisory continuity checks on observed field boxes, independent of class labels."""

from vision.field_geometry import iter_geometry

MAX_GAP_US = 500_000  # same observation gap allowed by the field counting line
FLAGS = ("observation_gap", "position_jump", "scale_jump")


def integrity_flags(result):
    """Return track ID -> review reasons for one source clip.

    Check successive *observed* boxes in the field geometry, including frames
    omitted by crop selection. Large changes can also arise from perspective or
    occlusion. Never drop, merge or relabel a track on these checks alone.
    """
    tracks = [row["track_id"] for row in result["tracks_detail"]]
    if (len(set(tracks)) != len(tracks)
            or any(type(tid) is not int or tid <= 0 for tid in tracks)):
        raise ValueError("Expected distinct positive track IDs")
    geometry = result.get("frame_geometry")
    if not geometry or geometry.get("frames") != result["frames"]:
        raise ValueError("Complete frame geometry is required to check track integrity")
    issues = {tid: set() for tid in tracks}
    previous = {}
    for _, elapsed, boxes in iter_geometry(geometry):
        for tid, *box in boxes:
            if tid not in issues:
                raise ValueError("Unexpected track in frame geometry")
            if tid in previous:
                last, old = previous[tid]
                if elapsed - last > MAX_GAP_US:
                    issues[tid].add("observation_gap")
                for axis in (0, 1):
                    before = old[axis + 2] - old[axis]
                    after = box[axis + 2] - box[axis]
                    size = max(before, after)
                    # Each coordinate is rounded to one millionth in storage.
                    if size - 2 * min(before, after) > 1e-6:
                        issues[tid].add("scale_jump")
                    displacement = abs((box[axis + 2] + box[axis])
                                       - (old[axis + 2] + old[axis])) / 2
                    if displacement - size > 1e-6:
                        issues[tid].add("position_jump")
            previous[tid] = elapsed, box
    if previous.keys() != issues.keys():
        raise ValueError("Track is missing from frame geometry")
    return {tid: [flag for flag in FLAGS if flag in reasons] for tid, reasons in issues.items()}
