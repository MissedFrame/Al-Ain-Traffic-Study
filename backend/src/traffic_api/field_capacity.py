"""Bounded read-ahead and whole-camera placement, independent of tracker state."""
from pathlib import Path
import math
import sqlite3
import time


def active_capture(control, now):
    """An enabled analysis-only queue can have no recording deadline."""
    return bool(control["enabled"] and (control.get("until") or 0) > now)


class CapacityPlanner:
    """Called under the owner lock. Keep assignments stable between changes in availability."""

    def __init__(self):
        self.cost = {}

    def observe(self, row, elapsed):
        seconds = row.get("seconds")
        if not seconds or seconds <= 0 or elapsed <= 0 or not math.isfinite(elapsed):
            return
        cid = row["camera"]
        # Limit the influence of one slow cold start or blocked catalog commit.
        sample = max(0.05, min(4.0, elapsed / seconds))
        self.cost[cid] = 0.75 * self.cost.get(cid, sample) + 0.25 * sample

    def place(self, owner, controls):
        lanes = [lane for lane in owner.lanes if not lane.cooling and not lane.tripped]
        if not lanes:
            return
        # Let healthy peers take new work while a returning worker re-proves
        # readiness. An all-worker outage must still permit a first retry.
        lanes = [lane for lane in lanes if not lane.rejoining or lane.worker is not None] or lanes
        enabled = [cid for cid in owner.ids if controls[cid]["enabled"]]
        new = [cid for cid in enabled if cid not in owner.assignments]
        if not new:
            return
        # Seed a restart from the most recent successful dispatch. A fresh campaign
        # starts with equal costs. Ordinary dispatch never moves a camera.
        for cid in new:
            if cid not in self.cost:
                cost = owner.store.recent_cost(cid)
                if cost:
                    self.cost[cid] = cost
        load = {lane: 0.0 for lane in lanes}
        for cid in enabled:
            lane = owner.assignments.get(cid)
            if lane in load:
                load[lane] += self.cost.get(cid, 1.0)
        for cid in sorted(new, key=lambda k: -self.cost.get(k, 1.0)):
            eligible = [lane for lane in lanes if cid not in lane.overhead_blocked]
            if not eligible:
                continue
            lane = min(eligible, key=load.get)
            owner.assignments[cid] = lane
            load[lane] += self.cost.get(cid, 1.0)

    def rejoin(self, owner, returning, controls):
        """Rebalance only after an outage. Never reserve media on a cold replacement.

        A handoff reduces the sum of squared loads if the donated cost is
        smaller than the difference between the two workers' loads. Only
        transfer whole cameras between jobs, under the same lock as leasing.
        """
        if not returning.rejoining or returning.cooling or returning.tripped:
            return False
        load = {lane: 0.0 for lane in owner.lanes if not lane.cooling and not lane.tripped}
        costs = {}
        now = time.time()
        for cid, lane in owner.assignments.items():
            if lane not in load or not controls[cid]["enabled"]:
                continue
            if not active_capture(controls[cid], now) and cid not in owner.leased and not owner.store.next_segment(cid):
                continue
            cost = self.cost.get(cid, 1.0)
            costs[cid] = cost
            load[lane] += cost
        if not costs:
            return False
        while True:
            best = None
            gain = 1e-8
            waiting = False
            for cid, cost in costs.items():
                if cid in returning.overhead_blocked:
                    continue
                source = owner.assignments[cid]
                improvement = cost * (load[source] - load[returning] - cost)
                if improvement <= gain:
                    continue
                if cid in owner.leased:
                    waiting = True
                    continue
                best, gain = cid, improvement
            if best is None:
                if not waiting:
                    returning.rejoining = False
                return False
            if returning.worker is None:
                return True  # Prewarm without taking ownership from a healthy worker.
            load[owner.assignments[best]] -= costs[best]
            load[returning] += costs[best]
            owner.assignments[best] = returning


def read_ahead(store, archive, cameras, current, stopping):
    """Warm the file cache for one next segment. Revalidate at real dispatch."""
    try:
        for cid in cameras:
            if stopping.is_set():
                return
            row = store.next_after(cid, current if current["camera"] == cid else None)
            if not row:
                continue
            path = Path(row["path"])
            if (not path.is_relative_to(archive / cid) or path.resolve() != path
                    or not path.is_file() or path.stat().st_nlink != 1):
                return
            with path.open("rb") as stream:
                for _ in range(8):
                    if stopping.is_set() or not stream.read(1024 * 1024):
                        break
            return
    except (OSError, sqlite3.Error, ValueError):
        # A speculative read never modifies the catalog or marks a failed segment.
        return
