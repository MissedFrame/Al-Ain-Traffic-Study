"""Plan an offline second pass on the revised matches of a sealed recording."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict

from . import evidence_review, uvh26_shadow as shadow, visual_pilot_crops as crops
from .uvh26_matching import matching_policy


POLICY_ID = 'revised_evidence_review_v2'


def opinion(views, label, consistent_heavy):
    """Apply endpoint and truck review only to this plan's unresolved votes."""
    rows = sorted(((v.stamp, v.match) for v in views), key=lambda pair: pair[0])
    baseline = evidence_review.summarize(rows, label)
    return evidence_review.evaluate(rows, label, baseline, consistent_heavy=consistent_heavy,
                                    include_stamps=True, unanimous_endpoint=True)


def _votes_needed(outcome, matching):
    # Estimate how many new agreeing votes could satisfy both support rules.
    # Prioritize close calls but don't forbid replacement of a marginal match.
    numerator, denominator = matching['min_agreement_fraction']
    n, support = outcome['independent_views'], outcome['supporting_views']
    deficit = numerator * n - denominator * support
    net = denominator - numerator
    return max(1, matching['min_supporting_views'] - support, (deficit + net - 1) // net)


def _independent_bounds(stamps, gap):
    """Earliest and latest ways to place a maximal set of independent votes."""
    earliest, latest = [], []
    for stamp in stamps:
        if not earliest or stamp - earliest[-1] >= gap:
            earliest.append(stamp)
    for stamp in reversed(stamps):
        if not latest or latest[-1] - stamp >= gap:
            latest.append(stamp)
    latest.reverse()
    return earliest, latest


def _adds_view(bounds, stamp, gap):
    # Greedy voting can move a later view to the next interval. Looking only
    # for a nearby match wrongly rejects e.g. 360 ms before 520 and 600 ms.
    # Count the maximal prefix and suffix that can coexist with this stamp.
    earliest, latest = bounds
    before = bisect_right(earliest, stamp - gap)
    after = len(latest) - bisect_left(latest, stamp + gap)
    return before + 1 + after > len(earliest)


def proposal_guard(track, baseline, previous, candidate, changed, *, family_flags):
    """Protect the production overlay while retaining the standalone outcome."""
    before, after = baseline['study_class'], candidate['study_class']
    if before == after:
        return ''
    if before != 'UNKNOWN':
        return 'withdrawal' if after == 'UNKNOWN' else 'class_switch'
    if track['study_class'] != 'UNKNOWN':
        return 'saved_class'
    if any(vote['reason'] in family_flags for vote in (track, baseline, previous)):
        return 'family_conflict'
    if previous['study_class'] not in ('UNKNOWN', after):
        return 'previous_class_conflict'
    if candidate['method'] == 'baseline' and (
            not changed or candidate['supporting_views'] <= baseline['votes'].get(after, 0)):
        # Removing a competing observation can make the same supporting
        # votes exceed the agreement threshold without new class evidence.
        return 'unsupported_gain'
    return ''


def recovery_plan(evidence, windows, first_pts, targets, views, limit):
    """Allocate at most the production replay's recovery budget, without pixels.

    Only eligible unresolved tracks enter this planner. Keep one proposal per
    temporal third. Prefer a new independent opportunity or a useful endpoint,
    then a complete, detailed native box. A frame can serve several tracks.
    """
    if not targets or not limit:
        return {}
    policy = shadow.query_aware_policy(production=True, revised=True)
    limit = min(limit, policy['recovery_frame_limit'])
    per_track = policy['recovery_views_per_track']
    matching = matching_policy()
    gap, span = matching['min_view_separation_us'], matching['min_support_span_us']
    width, height = evidence.source['source_width'], evidence.source['source_height']
    mapped = {k: sorted(v.stamp for v in views[k] if v.match.study_class is not None) for k in targets}
    bounds = {k: _independent_bounds(stamps, gap) for k, stamps in mapped.items()}
    needed = {k: _votes_needed(row, matching) for k, row in targets.items()}
    best = defaultdict(dict)
    for pts, stamp, _, objects in crops._projection_frames(evidence.trajectory, evidence.source, None):
        if pts in first_pts:
            continue
        for k, box in shadow._observed_boxes(objects).items():
            if k not in targets:
                continue
            start, end = windows[k]
            band = per_track * (stamp - start) // (end - start + 1)
            left, top, right, bottom = box
            size = min((right - left) * width, (bottom - top) * height)
            inside = min(left * width, top * height, (1 - right) * width, (1 - bottom) * height) >= 2
            stamps = mapped[k]
            independent = _adds_view(bounds[k], stamp, gap)
            endpoint = (bool(stamps) and stamps[-1] - stamps[0] < span
                        and max(stamp, stamps[-1]) - min(stamp, stamps[0]) >= span)
            rank = (independent or endpoint, endpoint, independent, inside, size, -stamp)
            if band not in best[k] or rank > best[k][band][0]:
                best[k][band] = (rank, pts, stamp)

    # Favor opportunities that could complete a decision and amortize a
    # shared inference. Give each track one turn before allocating seconds.
    demand = Counter(pts for bands in best.values() for _, pts, _ in bands.values())
    plan, scheduled = defaultdict(set), defaultdict(list)
    for _ in range(per_track):
        choices = []
        for k, bands in best.items():
            for rank, pts, stamp in bands.values():
                if all(abs(stamp - t) >= gap for t in scheduled[k]):
                    priority = (rank[0], needed[k] <= per_track, rank[3], -needed[k],
                                demand[pts], rank, -k)
                    choices.append((priority, k, pts, stamp))
        allocated = set()
        for _, k, pts, stamp in sorted(choices, reverse=True):
            if k in allocated or (pts not in plan and len(plan) >= limit):
                continue
            plan[pts].add(k)
            scheduled[k].append(stamp)
            allocated.add(k)
    return dict(plan)
