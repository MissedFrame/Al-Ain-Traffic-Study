"""Associate visible CVAT anchors with geometrically distinct observed tracks."""

from collections import defaultdict

CANDIDATE_IOU = 0.15
SUPPORT_IOU = 0.30
STRONG_IOU = 0.50
DISTINCT_IOU_MARGIN = 0.10
MIN_SUPPORT_FRAMES = 2
SWITCH_MAX_OWN_IOU = 0.10
SWITCH_MIN_ALTERNATE_IOU = 0.70


def overlap_iou(left, right):
    width = max(0.0, min(left[2], right[2]) - max(left[0], right[0]))
    height = max(0.0, min(left[3], right[3]) - max(left[1], right[1]))
    intersection = width * height
    if not intersection:
        return 0.0
    left_area = (left[2] - left[0]) * (left[3] - left[1])
    right_area = (right[2] - right[0]) * (right[3] - right[1])
    return intersection / (left_area + right_area - intersection)


def observed_identity_switches(previous, current):
    """Flag a disjoint track jump when another observed box continues either end.

    Inputs are mappings of track ID to observed box from nearby native frames.
    The caller bounds the time gap and retains the suspect points for inspection.
    """
    switches = {}
    for track_id in previous.keys() & current.keys():
        own_overlap = overlap_iou(previous[track_id], current[track_id])
        if own_overlap >= SWITCH_MAX_OWN_IOU:
            continue
        alternatives = []
        for other in (previous.keys() | current.keys()) - {track_id}:
            forwarded = overlap_iou(previous[track_id], current[other]) if other in current else 0.0
            received = overlap_iou(previous[other], current[track_id]) if other in previous else 0.0
            if max(forwarded, received) >= SWITCH_MIN_ALTERNATE_IOU:
                alternatives.append({"other_track_id": other, "old_box_forward_iou": forwarded,
                                     "new_box_backward_iou": received})
        if alternatives:
            switches[track_id] = {"same_track_iou": own_overlap, "other_tracks": alternatives}
    return switches


def _observed_overlaps(references, exact_frames):
    by_pts = defaultdict(list)
    for vehicle, reference in references.items():
        for anchor in reference["anchors"]:
            by_pts[anchor["pts"]].append((vehicle, anchor))

    candidates = defaultdict(lambda: defaultdict(dict))
    for pts, anchors in by_pts.items():
        for track_id, label, box, _, observed in exact_frames[pts]:
            if not observed:
                continue
            hits = {}
            for vehicle, anchor in anchors:
                overlap = overlap_iou(box, anchor["reference_box"])
                if vehicle not in hits or overlap > hits[vehicle][0]:
                    hits[vehicle] = overlap, anchor
            for vehicle, (overlap, anchor) in hits.items():
                if overlap < CANDIDATE_IOU:
                    continue
                rival = max((value for identity, (value, _) in hits.items() if identity != vehicle), default=0.0)
                candidates[vehicle][track_id][pts] = {
                    **anchor,
                    "trajectory_box": box,
                    "detector_label_at_anchor": label,
                    "iou": overlap,
                    "rival_reference_iou": rival,
                    "distinct_support": overlap >= SUPPORT_IOU and overlap - rival >= DISTINCT_IOU_MARGIN,
                }
    return candidates


def match_references(references, exact_frames, confirmed_track_ids):
    """Use native timestamps and observed boxes, with confirmation over the track lifecycle.

    Track labels are included in the output for diagnosis only. Each anchor timestamp
    contributes at most one observation per reference and track, including when the
    two annotators supplied separate shapes at the same frame.
    """
    overlaps = _observed_overlaps(references, exact_frames)
    candidates_by_vehicle = {}
    for vehicle in references:
        candidates = []
        for track_id, hits in overlaps[vehicle].items():
            evidence = sorted(hits.values(), key=lambda hit: hit["pts"])
            distinct = [hit for hit in evidence if hit["distinct_support"]]
            supported = sum(hit["iou"] >= SUPPORT_IOU for hit in evidence)
            peak = max(hit["iou"] for hit in evidence)
            confirmed = track_id in confirmed_track_ids
            strong = confirmed and supported >= MIN_SUPPORT_FRAMES and peak >= STRONG_IOU
            candidates.append({
                "source_track_id": track_id,
                "confirmed": confirmed,
                "at_least_0_30_frames": supported,
                "distinct_support_frames": len(distinct),
                "max_iou": peak,
                "strong": strong,
                "distinct": strong and len(distinct) >= MIN_SUPPORT_FRAMES
                and any(hit["iou"] >= STRONG_IOU for hit in distinct),
                "exact_pts_evidence": evidence,
            })
        candidates_by_vehicle[vehicle] = sorted(candidates, key=lambda row: (
            not row["confirmed"], -row["at_least_0_30_frames"], -row["max_iou"], row["source_track_id"],
        ))

    result = {}
    for vehicle, reference in references.items():
        candidates = candidates_by_vehicle[vehicle]
        strong = [row["source_track_id"] for row in candidates if row["strong"]]
        distinct = [row["source_track_id"] for row in candidates if row["distinct"]]
        # High overlap at a different timestamp can indicate an identity switch.
        # Discard an incidental rival peak only when the intended reference has
        # a clearly stronger visible box at that same timestamp.
        collisions = {}
        for track_id in strong:
            own_hits = overlaps[vehicle][track_id]
            rivals = set()
            for other in references.keys() - {vehicle}:
                for pts, hit in overlaps[other].get(track_id, {}).items():
                    own_iou = own_hits.get(pts, {}).get("iou", 0.0)
                    if hit["iou"] >= STRONG_IOU and own_iou - hit["iou"] < DISTINCT_IOU_MARGIN:
                        rivals.add(other)
            if rivals:
                collisions[str(track_id)] = sorted(rivals)

        selected = None
        if collisions:
            status = "ambiguous_shared_track"
        elif len(strong) > 1:
            status = "ambiguous_multiple_tracks"
        elif len(distinct) == 1:
            track_id, = distinct
            other_peak = any(
                candidate["confirmed"] and candidate["source_track_id"] != track_id
                and any(hit["iou"] >= STRONG_IOU and (
                    overlaps[vehicle][track_id].get(hit["pts"], {}).get("iou", 0.0) - hit["iou"]
                    < DISTINCT_IOU_MARGIN
                ) for hit in candidate["exact_pts_evidence"])
                for candidate in candidates
            )
            if other_peak:
                status = "ambiguous_multiple_tracks"
            else:
                selected, status = track_id, "matched"
        elif strong:
            status = "ambiguous_geometry"
        elif candidates:
            status = "weak_geometry"
        else:
            status = "no_observed_overlap"
        result[vehicle] = {
            **reference,
            "mapping_status": status,
            "source_track_id": selected,
            "candidates": candidates,
            "strong_candidates": strong,
            "overlaps_other_reference_identities": collisions,
        }
    return result
