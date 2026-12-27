"""Finite gate evidence and same-track origin/destination pairing for a single camera session."""

from collections import Counter
from datetime import datetime
from itertools import groupby

from backend.src.traffic_api.field_movements import counting_line
from backend.src.traffic_api.passage_engine import _advance_validated


class MovementState:
    def __init__(self, config, origin, labels):
        self.config, self.origin = config, origin
        self.routes = {(r["origin"], r["destination"]): r["turn"] for r in config.get("routes", [])}
        # A commissioned same-gate route can reverse within a few pixels.
        # Its two stable sides remain sufficient evidence of a U-turn.
        self.gates = [
            (g, counting_line(g["line"], allow_short_returns=(g["name"], g["name"]) in self.routes))
            for g in config["gates"]
        ]
        self.limit_us = round(config.get("max_travel_seconds", 120) * 1_000_000)
        self.sides, self.last, self.entries = {}, {}, {}
        self.counts = Counter({label: 0 for label in labels})
        self.quality = Counter(
            unmatched_entries=0,
            unmatched_exits=0,
            unmapped_routes=0,
            ambiguous_gates=0,
            expired_entries=0,
            wrong_direction=0,
            observation_gaps=0,
        )

    def _discard_entry(self, key):
        if self.entries.pop(key, None):
            self.quality["unmatched_entries"] += 1

    def end(self, key):
        self._discard_entry(key)
        self.sides.pop(key, None)
        self.last.pop(key, None)

    def observe(self, key, box, frame, timestamp, elapsed, confirmed):
        # Never infer a path across a hole in observations, even if the tracker
        # predicts through that hole and keeps the same identity.
        if key in self.last and elapsed - self.last[key] > 500_000:
            self.end(key)
            self.quality["observation_gaps"] += 1
        self.last[key] = elapsed
        sides = self.sides.setdefault(key, {})
        hits = []
        for gate, line in self.gates:
            name = gate["name"]
            sides[name], events = _advance_validated(
                line,
                sides.get(name),
                box=box,
                frame_id=frame,
                timestamp=timestamp,
                confirmed=confirmed,
                copy_state=False,
            )
            for event in events:
                role = "entry" if event["direction"] == gate["enter_direction"] else "exit"
                when = datetime.fromisoformat(event.pop("crossed_at"))
                event.update(
                    track_id=key,
                    gate=name,
                    role=role,
                    elapsed_us=round((when - self.origin).total_seconds() * 1_000_000),
                    allowed=gate.get("role", "both") in ("both", role),
                )
                hits.append(event)
        return sorted(hits, key=lambda e: e["elapsed_us"])

    def pair(self, row, hits, movements):
        key = row["track_id"]
        for time_us, group in groupby(hits, key=lambda e: e["elapsed_us"]):
            events = list(group)
            if len(events) > 1 or not events[0]["allowed"]:
                # Shared endpoints cannot establish which gate was traversed.
                self._discard_entry(key)
                if len(events) > 1:
                    self.quality["ambiguous_gates"] += 1
                for hit in events:
                    if not hit["allowed"]:
                        self.quality["wrong_direction"] += 1
                    else:
                        self.quality[
                            "unmatched_entries" if hit["role"] == "entry" else "unmatched_exits"
                        ] += 1
                continue
            event = events[0]
            if event["role"] == "entry":
                self._discard_entry(key)
                self.entries[key] = event
                continue
            entry = self.entries.pop(key, None)
            if not entry or not 0 < time_us - entry["elapsed_us"] <= self.limit_us:
                self.quality["unmatched_exits"] += 1
                if entry:
                    self.quality["unmatched_entries"] += 1
                    self.quality["expired_entries"] += 1
                continue
            pair = entry["gate"], event["gate"]
            # A reversal through a single gate is only a valid U-turn if mapped.
            turn = self.routes.get(pair) if self.routes or pair[0] == pair[1] else "weaving"
            if not turn:
                self.quality["unmapped_routes"] += 1
                continue
            row["movements"] += 1
            self.counts[row["study_class"]] += 1
            movements.append(
                dict(
                    track_id=key,
                    movement_index=row["movements"],
                    origin=pair[0],
                    destination=pair[1],
                    turn=turn,
                    entry_elapsed_us=entry["elapsed_us"],
                    exit_elapsed_us=time_us,
                    entry_direction=entry["direction"],
                    exit_direction=event["direction"],
                    entry_frame=entry["frame_after"],
                    exit_frame=event["frame_after"],
                )
            )

    def snapshot(self, result):
        return dict(
            movement_config=self.config,
            gate_events=result.gate_events,
            movements=result.movements,
            movement_counts=dict(self.counts),
            movement_quality=dict(self.quality, pending_entries=len(self.entries)),
        )
