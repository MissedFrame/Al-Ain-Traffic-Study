"""Detailed field evidence for ADG 39/2024, Table 9-26.

These are internal identifiers, not an assertion of an approved project code list.
The broad tracker decision stays intact for continuity with earlier recordings.
"""

from collections import Counter
import json
from typing import Literal, get_args


ReviewClass = Literal["MC", "CAR", "VAN", "BUS", "RIGID2", "RIGID3", "ARTIC3PLUS",
                      "OTHER", "UNKNOWN", "LV", "MV", "HV", "3W"]
REVIEW_CLASSES = get_args(ReviewClass)
LEGACY_GROUPS = ("LV", "MV", "HV", "3W")
DETAILED_CLASSES = tuple(c for c in REVIEW_CLASSES if c not in LEGACY_GROUPS)
DETAIL_FIELDS = ("itc_auto", "native_label", "itc_reason", "native_votes")
_TYPES = {
    "sedan": "CAR", "hatchback": "CAR", "suv": "CAR", "bus": "BUS", "twowheeler": "MC",
    "truck": "axle_check_needed", "van": "weight_check_needed", "lcv": "body_and_weight_check_needed",
    "minibus": "passenger_service_check_needed", "tempotraveller": "passenger_service_check_needed",
}
_BASE = {"CAR": "LV", "BUS": "HV", "MC": "MC"}


def validate_evidence(label, value):
    """Keep references printable and safe for inclusion in a shared handover."""
    if label not in REVIEW_CLASSES:
        raise ValueError("Unknown vehicle decision")
    if value is not None and not isinstance(value, str):
        raise ValueError("Use text for the evidence reference")
    reference = value.strip() if value else ""
    if reference and (len(reference) > 160 or not reference.isprintable()
                      or "://" in reference or "@" in reference or reference[0] in "=+-"):
        raise ValueError("Supply a short evidence reference without addresses or credentials")
    if not reference and label in ("VAN", "OTHER"):
        raise ValueError("For VAN cite the gross weight evidence. For OTHER identify the vehicle.")
    return reference or None


def detail(auto, support, votes):
    """Keep native independent votes, including fine-grained disagreements.

    Only resolve vehicles supported by the existing independent-view decision.
    Neither axle geometry, payload rating nor minibus use follows from vehicle size.
    """
    if (auto not in (*LEGACY_GROUPS, "MC", "UNKNOWN") or type(support) is not int or support < 0
            or not isinstance(votes, dict) or len(votes) > 131):
        raise ValueError("Invalid native vehicle evidence")
    groups = set()
    for key, count in votes.items():
        if (not isinstance(key, str) or not key.strip() or len(key) > 80 or not key.isprintable()
                or type(count) is not int or count <= 0):
            raise ValueError("Invalid native vehicle vote")
        normalized = "".join(c for c in key.casefold() if c.isalnum())
        groups.add(_TYPES.get(normalized, "vehicle_type_check_needed"))
    # At most 128 retained primary views plus three corroborating views.
    if sum(votes.values()) > 131:
        raise ValueError("Too many native vehicle observations")
    leaders = Counter(votes).most_common(2)
    native = leaders[0][0] if leaders and (len(leaders) == 1 or leaders[0][1] > leaders[1][1]) else None
    label = "UNKNOWN"
    if not groups:
        if auto == "MC":
            label, reason = "MC", "retained_motorcycle"
        else:
            reason = "no_native_votes"
    elif len(groups) > 1:
        reason = "conflicting_native_classes"
    else:
        group = next(iter(groups))
        if group not in _BASE:
            reason = group
        elif auto == "UNKNOWN" or support < 3 or sum(votes.values()) < support:
            reason = "insufficient_evidence"
        elif _BASE[group] != auto:
            reason = "conflicting_native_classes"
        else:
            label, reason = group, "independent_views"
    return dict(itc_auto=label, native_label=native, itc_reason=reason,
                native_votes=json.dumps(votes, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def validate_detail(record, auto, support):
    """Recalculate the detailed decision from retained votes without guessing missing evidence."""
    votes = record.get("native_votes")
    if not isinstance(votes, str) or len(votes) > 24000:
        raise ValueError("Missing native vehicle evidence")
    expected = detail(auto, support, json.loads(votes))
    if any(k not in record or record[k] != value for k, value in expected.items()):
        raise ValueError("Detailed vehicle class disagrees with source votes")
    return expected
