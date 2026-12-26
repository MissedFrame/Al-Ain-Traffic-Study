"""Conservative passenger-car proposals for a draft turning-movement recount.

The field classifier deliberately abstains on any disagreement. A small
minority of rider or three-wheeler matches can occur when another road user
passes a tracked car. Retain the conflict and the original field decision
for review, even when the TMC has enough evidence to propose a car.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from math import isfinite
from statistics import median


_CAR = {"Sedan", "Hatchback", "SUV"}
_PERMITTED = _CAR | {"Two-wheeler", "Three-wheeler", "MUV"}
_MIN_CAR_VIEWS = 10
_MIN_SHARE_PERCENT = 90


@dataclass(slots=True)
class TrackEvidence:
    """Accumulate vetoes across clips but never sum cumulative vote snapshots."""

    veto: bool = False
    native_votes: str = ""
    support: int = 0
    views: int = 0
    route_votes: str = ""

    def observe(self, row, *, review_conflict=False):
        """Read one validated field snapshot for this session and track."""
        if self.veto:
            return
        # Older archives retain the detector label per segment. Newer ones
        # can also flag any frame where the detector and tracker disagreed.
        if (
            review_conflict
            or row.get("label") != "car"
            or row.get("label_consistent", True) is not True
            or row["study_class"] not in ("LV", "UNKNOWN")
            or "conflict" in row["reason"].lower()
            or not row.get("native_votes")
        ):
            self.veto = True
            return

        votes = json.loads(row["native_votes"])
        sedan_hatch = votes.get("Sedan", 0) + votes.get("Hatchback", 0)
        cars = sedan_hatch + votes.get("SUV", 0)
        # Even isolated LCV/van/truck/people-carrier evidence can indicate
        # a pickup or a minibus. Do not resolve these from proportions.
        # Permit a single MUV only with strong sedan/hatchback evidence.
        if votes.keys() - _PERMITTED or (
            votes.get("MUV", 0) and (votes["MUV"] != 1 or 3 * sedan_hatch < 2 * sum(votes.values()))
        ):
            self.veto = True
            return

        self.native_votes = self.route_votes = ""
        self.support = self.views = 0
        if (
            row["study_class"] == "LV"
            and row["reason"] == "consistent_track_votes"
            and row["itc_reason"] == "conflicting_native_classes"
            and row["supporting_views"] == cars
        ):
            self.views = sum(votes.values())
            self.support = cars
            if cars >= _MIN_CAR_VIEWS and 100 * cars >= _MIN_SHARE_PERCENT * self.views:
                self.native_votes = row["native_votes"]
            elif (
                not votes.get("MUV")
                and self.views >= 5
                and cars >= 4
                and sedan_hatch >= 3
                and 1 <= self.views - cars <= 3
                and cars >= 2 * (self.views - cars)
                and cars - (self.views - cars) >= 3
            ):
                # This weaker vote alone never changes a class. It needs
                # measurements from both gates and other independent tracks.
                self.route_votes = row["native_votes"]


def _eligible(event):
    return (
        event.get("kind") == "movement"
        and event.get("decision") == "pending"
        and event.get("unstable") is False
        and event.get("vehicle_class") == "UNKNOWN"
        and event.get("class_revision") == 0
        and event.get("class_conflict") is True
        and event.get("broad_class") == "LV"
    )


def apply_vehicle_evidence(event, evidence: TrackEvidence | None):
    """Propose a class only for an unreviewed movement with stable identity."""
    if evidence is not None and not evidence.veto and evidence.native_votes and _eligible(event):
        event.update(
            field_vehicle_class="UNKNOWN",
            class_method="uvh_passenger_consensus_v1",
            class_proposal="CAR",
            class_support=evidence.support,
            class_views=evidence.views,
            class_native_votes=evidence.native_votes,
            vehicle_class="CAR",
        )


def _measure(event):
    """Pair comparable regions within the same camera, session and route."""
    cells, dimensions = [], []
    for side in ("entry", "exit"):
        box = event.get(side + "_box")
        if not box or len(box) != 4 or not all(isfinite(v) for v in box):
            return None
        left, top, right, bottom = box
        # Truncated or tiny detections cannot distinguish a rider from a car.
        if not (0.001 < left < right < 0.999 and 0.001 < top < bottom < 0.999):
            return None
        width, height = right - left, bottom - top
        if min(width, height) < 0.02:
            return None
        cells.extend((round((left + right) * 5), round(bottom * 10)))
        dimensions.extend((width, height, width / height))
    return (event["session_id"], event["route_id"], *cells), dimensions


def _similar(sample, typical):
    return all(0.8 * center <= value <= 1.2 * center for value, center in zip(sample, typical, strict=True))


def apply_route_evidence(events, evidence, trusted):
    """Corroborate only car versus rider conflicts against unambiguous field cars.

    Use each track once. Gate position, scale and aspect are corroborating
    checks, never votes. No other proposal or human correction can seed a
    reference cohort. The robust medians are calculated once per occupied
    region so long surveys need no quadratic nearest-neighbour search.
    """
    counts = Counter((e["session_id"], e["track_id"]) for e in events)
    groups, candidates = defaultdict(list), []
    for event in events:
        key = event["session_id"], event["track_id"]
        if (
            counts[key] != 1
            or event.get("kind") != "movement"
            or event.get("unstable") is not False
            or event.get("decision") != "pending"
            or event.get("class_revision") != 0
            or event.get("broad_class") != "LV"
            or event.get("class_proposal")
            or event.get("recovered")
            or event.get("recovery")
        ):
            continue
        reference = (
            key in trusted and event.get("vehicle_class") == "CAR" and event.get("class_conflict") is False
        )
        item = evidence.get(key)
        if not reference and (not item or item.veto or not item.route_votes or not _eligible(event)):
            continue
        measured = _measure(event)
        if measured is None:
            continue
        region, dimensions = measured
        if reference:
            groups[region].append(dimensions)
        else:
            candidates.append((event, item, region, dimensions))
    typical = {}
    for region, samples in groups.items():
        if len(samples) < 10:
            continue
        center = tuple(map(median, zip(*samples, strict=True)))
        # Reject mixed-size clusters even if their median looks plausible.
        if 4 * sum(_similar(sample, center) for sample in samples) >= 3 * len(samples):
            typical[region] = center
    for event, item, region, dimensions in candidates:
        if region in typical and _similar(dimensions, typical[region]):
            event.update(
                field_vehicle_class="UNKNOWN",
                class_method="uvh_route_consensus_v2",
                class_proposal="CAR",
                class_support=item.support,
                class_views=item.views,
                class_native_votes=item.route_votes,
                class_peer_count=len(groups[region]),
                vehicle_class="CAR",
            )
