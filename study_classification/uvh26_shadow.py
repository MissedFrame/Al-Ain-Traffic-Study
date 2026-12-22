"""Evaluate a query-aware UVH-26 policy on sealed recording evidence."""

from bisect import bisect_left
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from time import perf_counter

from . import recording_visual_classification as pilot, visual_pilot_crops as crops
from .recording_uvh26 import _has_area, _is_observed, uvh26_review_flag
from .uvh26_matching import classify_track, match_frame, matching_policy
from .uvh26_revised import REVISED_POLICY, compare_queries


_FRAME_INTERVAL_US = 100_000
_RECOVERY_PER_TRACK = 3
_DEFAULT_FRAME_LIMIT = 128
_MAX_FRAME_LIMIT = 512
_REVIEW_REASONS = frozenset({'motorcycle_family_conflict', 'car_to_heavy_vehicle'})
QUERY_AWARE_POLICY_ID = 'uvh26_query_aware_v1'
REVISED_POLICY_ID = 'uvh26_revised_matching_v1'


def query_aware_policy(recovery_frame_limit=_DEFAULT_FRAME_LIMIT, *, production=False, revised=False):
    policy = {'policy_id': QUERY_AWARE_POLICY_ID if production else 'uvh26_query_aware_shadow_v1',
            'first_interval_us': _FRAME_INTERVAL_US, 'recovery_views_per_track': _RECOVERY_PER_TRACK,
            'recovery_frame_limit': recovery_frame_limit, 'query_aware': True, 'matching': matching_policy()}
    if revised:
        policy.update(policy_id=REVISED_POLICY_ID if production else 'uvh26_revised_matching_shadow_v1',
                      same_query=dict(REVISED_POLICY), recovery_policy_id=QUERY_AWARE_POLICY_ID)
    return policy


@dataclass(frozen=True)
class ShadowResult:
    first_rows: list[dict]
    rows: list[dict]
    eligible_frames: int
    first_frames: int
    recovery_frames: int
    recovery_tracks: int
    first_seconds: float
    recovery_seconds: float
    policy: dict


def _observed_boxes(objects):
    boxes = {}
    for track_id, _, box, confirmed, detected in objects:
        if _is_observed(confirmed, detected) and _has_area(box):
            if track_id in boxes:
                raise ValueError('Observed trajectory repeats a track in a native frame')
            boxes[track_id] = box
    return boxes


def _first_plan(trajectory, source, tracks, matching, cancelled, *, opportunities=None):
    clocks, bins, first_independent, last_observed = [], {}, {}, {}
    separation = matching['min_view_separation_us']
    minimum_views = matching['min_supporting_views']
    eligible_frames = 0
    for pts, stamp, _, objects in crops._projection_frames(trajectory, source, cancelled):
        clocks.append(pts)
        present = tracks.keys() & _observed_boxes(objects).keys()
        if present:
            eligible_frames += 1
            bins.setdefault(stamp // _FRAME_INTERVAL_US, pts)
        for track_id in present:
            if opportunities is not None:
                count, start, _ = opportunities.get(track_id, (0, stamp, stamp))
                opportunities[track_id] = count + 1, start, stamp
            last_observed[track_id] = stamp
            independent = first_independent.setdefault(track_id, [])
            if len(independent) < minimum_views and (not independent or stamp - independent[-1] >= separation):
                independent.append(stamp)
    windows = {track_id: (independent[0], last_observed[track_id])
               for track_id, independent in first_independent.items()
               if (len(independent) == minimum_views
                   and last_observed[track_id] - independent[0] >= matching['min_support_span_us'])}
    return clocks, list(bins.values()), windows, eligible_frames


def _nearby_view(stamps, stamp, separation):
    index = bisect_left(stamps, stamp)
    return ((index < len(stamps) and stamps[index] - stamp < separation)
            or (index > 0 and stamp - stamps[index - 1] < separation))


def _recovery_plan(trajectory, source, windows, first_pts, observations, matching, frame_limit, cancelled):
    if not frame_limit or not windows:
        return {}
    width, height = source['source_width'], source['source_height']
    separation = matching['min_view_separation_us']
    mapped = {key: [stamp for stamp, match in observations.get(key, ()) if match.study_class is not None]
              for key in windows}
    best = defaultdict(dict)
    for pts, stamp, _, objects in crops._projection_frames(trajectory, source, cancelled):
        if pts in first_pts:
            continue
        for track_id, box in _observed_boxes(objects).items():
            if track_id not in windows:
                continue
            start, end = windows[track_id]
            band = _RECOVERY_PER_TRACK * (stamp - start) // (end - start + 1)
            left, top, right, bottom = box
            short_side = min((right - left) * width, (bottom - top) * height)
            inside = min(left * width, top * height, (1 - right) * width, (1 - bottom) * height) >= 2
            # Prefer adding a temporally independent mapped view, then useful native pixels.
            rank = (not _nearby_view(mapped[track_id], stamp, separation), inside, short_side, -stamp)
            previous = best[track_id].get(band)
            if previous is None or rank > previous[0]:
                best[track_id][band] = (rank, pts, stamp)

    # Give each track a turn before adding a second or third view. Frames shared by
    # multiple tracks consume one slot. A track can only vote in its selected slots.
    proposals = {key: iter(sorted(bands.values(), reverse=True)) for key, bands in sorted(best.items())}
    selected = defaultdict(set)
    selected_stamps = defaultdict(list)
    for _ in range(_RECOVERY_PER_TRACK):
        for track_id, candidates in proposals.items():
            while pick := next(candidates, None):
                _, pts, stamp = pick
                if (all(abs(stamp - prior) >= separation for prior in selected_stamps[track_id])
                        and (pts in selected or len(selected) < frame_limit)):
                    selected[pts].add(track_id)
                    selected_stamps[track_id].append(stamp)
                    break
    return dict(selected)


def _score(*, media, trajectory, source, run, fingerprint, clocks, selected, detector, targets,
           phase, progress, cancelled, revised=False, planning=None):
    import numpy as np

    observations, images, pending = defaultdict(list), [], []
    native_pixels = source['source_width'] * source['source_height']
    batch_size = max(1, min(8, pilot.SCORE_BATCH_PIXELS // native_pixels))
    scored = 0

    def flush():
        nonlocal scored
        if not images:
            return
        crops._check_cancelled(cancelled)
        try:
            predictions = (detector.predict_query_evidence(images) if revised
                           else detector.predict_query_aware(images))
            for (pts, stamp, boxes), detections in zip(pending, predictions, strict=True):
                if revised:
                    original, detections, changes = compare_queries(detections)
                matches = match_frame(boxes, detections)
                if revised and planning is not None:
                    # Keep v4 recovery targets and timestamps even when the revised
                    # match would already decide a class in the first pass.
                    baseline = match_frame(boxes, original) if changes else matches
                    for source_id, match in baseline.items():
                        if source_id in targets[pts]:
                            planning[source_id].append((stamp, match))
                for source_id, match in matches.items():
                    if source_id in targets[pts]:
                        observations[source_id].append((stamp, match))
        except InterruptedError:
            raise
        except Exception as error:
            raise pilot.PilotModelError('Query-aware UVH-26 scoring did not complete') from error
        scored += len(images)
        images.clear()
        pending.clear()
        if progress is not None:
            progress(phase, scored, len(selected))

    with closing(crops._projection_frames(trajectory, source, cancelled)) as frames:
        def visit(pts, image):
            for frame_pts, stamp, _, objects in frames:
                if frame_pts >= pts:
                    if frame_pts != pts:
                        break
                    pending.append((pts, stamp, _observed_boxes(objects)))
                    images.append(np.asarray(image))
                    if len(images) == batch_size:
                        flush()
                    return
            raise ValueError('Native inference frame has no matching saved trajectory PTS')

        wanted = {pts: (pts,) for pts in selected}
        crops._visit_native_crops(media, wanted, clocks, run, source, fingerprint, visit, cancelled=cancelled)
        for _ in frames:
            pass  # Always finish the digest of the saved trajectory.
    flush()
    if scored != len(selected):
        raise ValueError('Native frame visitor did not score every selected shadow frame')
    return observations


def _decision(track_id, track, observations):
    result = classify_track(observations)
    study_class = result['study_class']
    flag = uvh26_review_flag(track['observed_label'], study_class)
    return {'source_track_id': track_id, 'track_id': track['track_id'],
            'study_class': 'UNKNOWN' if flag else study_class, 'reason': flag or result['reason']}


def score_shadow(*, media, trajectory, source, run, fingerprint, tracks, detector,
                 recovery_frame_limit=_DEFAULT_FRAME_LIMIT, cancelled=None, progress=None, revised=False):
    """Score the saved motor cohort in two bounded passes without publishing receipts."""
    if type(recovery_frame_limit) is not int or not 0 <= recovery_frame_limit <= _MAX_FRAME_LIMIT:
        raise ValueError(f'Recovery frame limit must be between 0 and {_MAX_FRAME_LIMIT}')
    matching = matching_policy()
    started = perf_counter()
    clocks, first_pts, windows, eligible_frames = _first_plan(trajectory, source, tracks, matching, cancelled)
    inputs = dict(media=media, trajectory=trajectory, source=source, run=run, fingerprint=fingerprint,
                  clocks=clocks, detector=detector, progress=progress, cancelled=cancelled, revised=revised)
    planning = defaultdict(list) if revised else None
    observations = _score(**inputs, selected=first_pts, targets=dict.fromkeys(first_pts, tracks), phase='first',
                          planning=planning)
    first_rows = [_decision(key, track, observations.get(key, ())) for key, track in sorted(tracks.items())]
    first_seconds = perf_counter() - started

    started = perf_counter()
    plan_rows = ([_decision(key, tracks[key], planning.get(key, ())) for key in windows]
                 if revised else first_rows)
    targets = {key: windows[key] for row in plan_rows if row['study_class'] == 'UNKNOWN'
               and row['reason'] not in _REVIEW_REASONS and (key := row['source_track_id']) in windows}
    plan = _recovery_plan(trajectory, source, targets, set(first_pts), planning if revised else observations, matching,
                          recovery_frame_limit, cancelled)
    del planning
    recovered = _score(**inputs, selected=plan, targets=plan, phase='recovery') if plan else {}
    rows = []
    for first in first_rows:
        key = first['source_track_id']
        if key not in recovered:
            rows.append(first)
            continue
        # Combine all raw matches in PTS order inside classify_track. Thinning the
        # two passes separately can discard a later match that is still eligible.
        rows.append(_decision(key, tracks[key], [*observations.get(key, ()), *recovered[key]]))
    crops._check_cancelled(cancelled)
    return ShadowResult(first_rows=first_rows, rows=rows, eligible_frames=eligible_frames,
                        first_frames=len(first_pts), recovery_frames=len(plan),
                        recovery_tracks=len(set().union(*plan.values())), first_seconds=first_seconds,
                        recovery_seconds=perf_counter() - started,
                        policy=query_aware_policy(recovery_frame_limit, revised=revised))
