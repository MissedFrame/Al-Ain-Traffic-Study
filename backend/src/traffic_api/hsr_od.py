"""HSR weaving distributions and independent counts. No inference across blind spots."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .hsr_atc import identifier, quarter


class ODReview(BaseModel):
    """One separately observed cell, or a declared blind route with no reference count."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    location_id: str
    start_local: str
    origin: str
    destination: str
    count: int | None = Field(ge=0, le=999_999_999)
    method: Literal["manual", "independent"]
    reviewer: str
    reference: str
    blind: bool = False

    @field_validator("location_id", "origin", "destination", "reviewer", "reference")
    @classmethod
    def valid_name(cls, value):
        return identifier(value)

    @field_validator("start_local")
    @classmethod
    def valid_quarter(cls, value):
        return quarter(value)

    @model_validator(mode="after")
    def valid_count(self):
        if self.count is None and not self.blind:
            raise ValueError("Only a declared blind path may omit the OD reference count")
        return self


def review_index(rows):
    indexed = {}
    for item in rows:
        row = ODReview.model_validate(item)
        key = row.location_id, row.start_local, row.origin, row.destination
        if key in indexed:
            raise ValueError("Duplicate OD review for the same site, quarter and route")
        indexed[key] = row
    return indexed


# These are session diagnostics, not a count of distinct missing trips. Categories can overlap.
GATE_COUNTERS = (
    "pending_entries", "unmatched_entries", "unmatched_exits", "unmapped_routes",
    "wrong_direction", "ambiguous_gates", "expired_entries", "observation_gaps",
)
ISSUE_COUNTERS = (
    "blind_paths", "uncertain_groups", "unresolved_class_conflicts", "disagreement_cells",
    "unresolved_gates", "sites_without_routes", "incomplete_route_groups", "single_exit_groups",
)
REPORT_COUNTERS = (
    "tracked_movements", "excluded_events", "uncertain_movements", "class_conflicts", "origin_quarters",
    "tracked_share_groups", "reference_groups", "reference_share_groups", "reference_cells",
    "comparable_cells", "absolute_count_difference", *ISSUE_COUNTERS,
)


def _share(count, total):
    return round(100 * count / total, 6) if total else None


class ODReport:
    """Keep only route-quarter data in memory. Source events stream to raw/video-events.ndjson."""

    def __init__(self, grid, sites, reviews):
        self.sites = {s["id"]: s for s in sites if s["kind"] == "OD"}
        self.groups = defaultdict(dict)
        self.expected = defaultdict(set)
        self.origins = {}
        self.destinations = set()
        self.reviews = {}
        pending = review_index(reviews)
        for key, (origin, destination, _) in grid.items():
            kind, site, start, _ = key
            if kind != "OD":
                continue
            self.sites.setdefault(site, {})
            group = self.groups[site, start, origin]
            if destination in group:
                raise ValueError("Duplicate OD route in a site quarter")
            group[destination] = key
            self.origins[key] = origin
            self.expected[site, origin].add(destination)
            self.destinations.add(destination)
            review = pending.pop((site, start, origin, destination), None)
            if review:
                self.reviews[key] = review
        if pending:
            raise ValueError("OD review must match a planned weaving site, exit quarter and route")
        # Field plans allow up to 30 sites with 12 gates each. Bound the width of untrusted grids too.
        if len(self.destinations) > 360:
            raise ValueError("Split OD reports with more than 360 distinct destination names")
        self.destinations = sorted(self.destinations)
        self.uncertain = set()
        self.conflicts = Counter()
        self.stats = defaultdict(Counter)
        self.matrix = {}

    def observe(self, key, event, excluded):
        _, site, start, _ = key
        stats = self.stats[site]
        if excluded:
            stats["excluded_events"] += 1
        else:
            stats["tracked_movements"] += 1
            if event.get("conflict"):
                stats["class_conflicts"] += 1
                self.conflicts[key] += 1
                if not event.get("manual") or event["manual"] == "UNKNOWN":
                    stats["unresolved_class_conflicts"] += 1
        if not event.get("uncertain_quarter"):
            return
        # Also protect a neighbouring quarter that could have received this exit.
        # Keep the observed movement only in its nominal bin, never clone an identity.
        if not excluded:
            stats["uncertain_movements"] += 1
        origin = self.origins.get(key, event.get("origin"))
        if (site, start, origin) in self.groups:
            self.uncertain.add((site, start, origin))
        uncertainty = event.get("sync_uncertainty_ms", self.sites.get(site, {}).get("sync_uncertainty_ms"))
        if event.get("exit_local") and uncertainty:
            instant = datetime.fromisoformat(event["exit_local"])
            margin = timedelta(milliseconds=uncertainty)
            at = instant - margin
            at = at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)
            while at <= instant + margin:
                group = (site, at.isoformat(), origin)
                if group in self.groups:
                    self.uncertain.add(group)
                at += timedelta(minutes=15)

    def summarize(self, records, issues):
        for group_key, routes in self.groups.items():
            site, _, origin = group_key
            stats = self.stats[site]
            stats["origin_quarters"] += 1
            flags = []
            valid_routes = bool(origin and "" not in routes and self.expected[site, origin] == routes.keys())
            if not valid_routes:
                flags.append("incomplete_routes")
                stats["incomplete_route_groups"] += 1
            if len(routes) == 1:
                flags.append("single_exit")
                stats["single_exit_groups"] += 1
            calibrated = self.sites[site].get("calibrated", True)
            if not calibrated:
                flags.append("uncalibrated")
            if group_key in self.uncertain:
                flags.append("uncertain_quarter")
                stats["uncertain_groups"] += 1
            unresolved = self.sites[site].get("unresolved", 0)
            if unresolved:
                flags.append("site_unresolved_gates")

            references = []
            observed = []
            states = set()
            for key in routes.values():
                row = records[key]
                reference = self.reviews.get(key)
                if reference and reference.blind:
                    # Covered video is not proof of a visible trip through a blind section.
                    stats["blind_paths"] += 1
                    if "blind" not in flags:
                        flags.append("blind")
                    if row["observed_total"]:
                        row["coverage"] = "partial"
                    else:
                        row["coverage"] = "missing"
                        row["observed_total"] = None
                if reference and reference.count is not None:
                    references.append(reference.count)
                    stats["reference_cells"] += 1
                if row["observed_total"] is not None:
                    observed.append(row["observed_total"])
                states.add(row["coverage"])
            state = next(iter(states)) if len(states) == 1 else "partial"
            if state == "complete" and not (valid_routes and calibrated):
                state = "partial"
            tracked_total = sum(observed) if observed else None
            reference_total = sum(references) if valid_routes and len(references) == len(routes) else None
            if state != "complete":
                flags.append(state)
            if references and reference_total is None:
                flags.append("partial_reference")
            if reference_total is not None:
                stats["reference_groups"] += 1
            if tracked_total == 0:
                flags.append("zero_total")

            comparable = calibrated and group_key not in self.uncertain and valid_routes
            # A single through route is useful for counting but cannot establish a weaving split.
            split = len(routes) > 1
            # Gate diagnostics cover the site, so we cannot isolate the affected origin or quarter.
            denominator = tracked_total if split and state == "complete" and comparable and not unresolved else None
            if denominator:
                stats["tracked_share_groups"] += 1
            if split and reference_total:
                stats["reference_share_groups"] += 1
            for key in routes.values():
                row = records[key]
                reference = self.reviews.get(key)
                count = reference.count if reference else None
                row["share"] = _share(row["observed_total"], denominator)
                row["reference_share"] = _share(count, reference_total) if split else None
                row["delta"] = None
                if count is not None and comparable and row["coverage"] == "complete":
                    stats["comparable_cells"] += 1
                    row["delta"] = row["observed_total"] - count
                    stats["absolute_count_difference"] += abs(row["delta"])
                    if row["delta"]:
                        stats["disagreement_cells"] += 1
                        if "reference_disagreement" not in flags:
                            flags.append("reference_disagreement")
            self.matrix[group_key] = [state, tracked_total, reference_total, ", ".join(flags)]

        summary = Counter(dict.fromkeys(REPORT_COUNTERS, 0), sites=len(self.sites))
        for site, details in self.sites.items():
            stats = self.stats[site]
            stats["unresolved_gates"] = details.get("unresolved", 0)
            if not stats["origin_quarters"]:
                stats["sites_without_routes"] += 1
            summary.update(stats)
        for name in ISSUE_COUNTERS:
            if summary[name]:
                issues["od_" + name] += summary[name]
        return dict(summary)

    def tables(self, records):
        if not self.sites:
            return
        prefixes = ("tracked_count_", "tracked_pct_", "reference_count_", "reference_pct_")
        yield (
            "OD matrix",
            [
                "location_id", "start_local", "origin", "coverage", "observed_total",
                "reference_total", "flags",
                *(prefix + dest for dest in self.destinations for prefix in prefixes),
            ],
            self._matrix_rows(records),
        )
        yield (
            "OD comparison",
            [
                "location_id", "start_local", "origin", "destination", "movement", "coverage",
                "tracked_count", "reference_count", "tracked_minus_reference", "tracked_pct",
                "reference_pct", "difference_pp", "blind", "method", "reviewer", "reference",
                "class_conflicts", "origin_flags",
            ],
            self._comparison_rows(records),
        )
        yield (
            "OD diagnostics",
            ["location_id", *REPORT_COUNTERS, *GATE_COUNTERS],
            (
                [
                    site, *(self.stats[site][k] for k in REPORT_COUNTERS),
                    *(self.sites[site].get("quality", {}).get(k) for k in GATE_COUNTERS),
                ]
                for site in sorted(self.sites)
            ),
        )

    def _matrix_rows(self, records):
        for group in sorted(self.groups):
            row = [*group, *self.matrix[group]]
            for dest in self.destinations:
                key = self.groups[group].get(dest)
                if key is None:
                    row.extend([None] * 4)
                else:
                    ref = self.reviews.get(key)
                    result = records[key]
                    row.extend([
                        result["observed_total"], result["share"],
                        ref.count if ref else None, result["reference_share"],
                    ])
            yield row

    def _comparison_rows(self, records):
        for group in sorted(self.groups):
            for destination, key in sorted(self.groups[group].items()):
                row = records[key]
                ref = self.reviews.get(key)
                share, other = row["share"], row["reference_share"]
                delta = round(share - other, 6) if share is not None and other is not None else None
                yield [
                    *group, destination, key[3], row["coverage"], row["observed_total"],
                    ref.count if ref else None, row["delta"], share, other, delta,
                    ref.blind if ref else None, ref.method if ref else None, ref.reviewer if ref else None,
                    ref.reference if ref else None, self.conflicts[key], self.matrix[group][-1],
                ]
