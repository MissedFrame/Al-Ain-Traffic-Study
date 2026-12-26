"""Review suggestions use recorded gate events and never increment automatic counts."""

import unittest

from traffic_api.tmc_engine import recount


def gate(name, y, direction="negative_to_positive"):
    return {"name": name, "line": [0.1, y, 0.9, y], "enter_direction": direction}


def plan():
    return {
        "kind": "turning",
        "gates": [gate("N", 0.3), gate("S", 0.7, "positive_to_negative")],
        "routes": [{"origin": "N", "destination": "S", "turn": "Through"}],
    }


def rows(exit_id=2, gap=420_000):
    return [
        (1 + i, 120_000 * i, 1, [0.45, y - 0.1, 0.55, y], True)
        for i, y in enumerate([0.20, 0.25, 0.31, 0.37, 0.41])
    ] + [
        (9 + i, 480_000 + gap + 120_000 * i, exit_id, [0.45, y - 0.1, 0.55, y], True)
        for i, y in enumerate([0.59, 0.63, 0.69, 0.75, 0.8])
    ]


class RecoveryTests(unittest.TestCase):
    def assert_no_proposal(self, data, cfg=None):
        result = recount(cfg or plan(), data)
        self.assertEqual(result["quality"]["recovery_candidates"], 0)
        for event in result["events"]:
            self.assertFalse({"_fragment", "recovery", "recovery_partner"} & event.keys())
            if event["reason"] == "entry_without_exit":
                self.assertIsNone(event["exit_us"])
                self.assertIsNone(event["route_id"])

    def test_split_track_preserves_both_crossings_for_review_only(self):
        data = rows()
        result = recount(plan(), data, sensitivity=True)
        self.assertEqual(result["quality"]["recovery_candidates"], 1)
        self.assertEqual(result["quality"]["movements"], 0)
        self.assertEqual(result["quality"]["exceptions"], 2)
        entry, departure = result["events"]
        self.assertEqual(entry["reason"], "entry_without_exit")
        self.assertEqual(departure["reason"], "exit_without_entry")
        self.assertEqual(
            entry["recovery"],
            {
                "method": "split_track",
                "entry_track_id": 1,
                "exit_track_id": 2,
                "exit_ordinal": 1,
                "gap_us": 420_000,
                "entry_last_frame": 5,
                "exit_first_frame": 9,
            },
        )
        self.assertEqual(departure["recovery_partner"], {"entry_track_id": 1, "entry_ordinal": 1})
        self.assertEqual((entry["origin"], entry["destination"], entry["route_id"]), ("N", "S", "R001"))
        self.assertIsNone(departure["route_id"])
        self.assertIsNone(departure["entry_us"])
        self.assertEqual((entry["entry_before"], entry["entry_frame"], entry["entry_us"]), (2, 3, 220000))
        self.assertEqual((entry["exit_before"], entry["exit_frame"], entry["exit_us"]), (11, 12, 1160000))
        for row, source in [(entry, data[:5]), (departure, data[5:])]:
            self.assertNotIn("_fragment", row)
            self.assertEqual(row["kind"], "exception")
            self.assertEqual(row["path"], [[0.5, r[3][-1]] for r in source])

    def test_same_id_only_proposes_when_continuity_was_lost(self):
        uninterrupted = recount(plan(), rows(exit_id=1))
        self.assertEqual(uninterrupted["quality"]["movements"], 1)
        self.assertEqual(uninterrupted["quality"]["recovery_candidates"], 0)
        result = recount(plan(), rows(exit_id=1, gap=550_000))
        self.assertEqual(result["quality"]["movements"], 0)
        self.assertEqual(result["quality"]["observation_gap"], 1)
        gap, entry, departure = result["events"]
        self.assertEqual(gap["reason"], "observation_gap")
        self.assertEqual(entry["recovery"]["method"], "same_track_gap")
        self.assertEqual(entry["recovery"]["exit_ordinal"], departure["ordinal"])
        self.assertEqual(departure["recovery_partner"]["entry_ordinal"], entry["ordinal"])

    def test_competing_entry_or_exit_never_breaks_ties_by_id(self):
        data = rows()
        for competing in (data[:5], data[5:]):
            extra = [(f, t, 3, b, c) for f, t, _, b, c in competing]
            self.assert_no_proposal(sorted(data + extra))

    def test_old_identity_reappearing_before_exit_vetoes_link(self):
        # Both tracks are visible on frame ten. The earlier ID had already
        # expired and restarted, so its gap marker must veto the proposal.
        data = sorted(rows() + [(10, 1_020_000, 1, [0.3, 0.6, 0.4, 0.7], True)])
        self.assertEqual(recount(plan(), data)["quality"]["observation_gap"], 1)
        self.assert_no_proposal(data)

    def test_isolated_detection_must_corroborate_same_id_continuation(self):
        # Two 550 ms gaps separated by a single confirmed measurement.
        data = [(f, 2 * t, tid, b, c) for f, t, tid, b, c in rows(1, 550_000)]
        data.insert(5, (7, 1_510_000, 1, [0.45, 0.4, 0.55, 0.5], True))
        result = recount(plan(), data)
        self.assertEqual(result["quality"]["recovery_candidates"], 1)
        self.assertEqual(result["quality"]["movements"], 0)
        self.assertEqual(result["quality"]["observation_gap"], 2)
        self.assert_no_proposal([(f, t, 2 if f >= 9 else tid, b, c) for f, t, tid, b, c in data])
        data[5][3][:] = [0.60, 0.4, 0.70, 0.5]
        self.assert_no_proposal(data)

    def test_blind_unmapped_timed_out_and_competing_gates(self):
        cfg = plan()
        cfg["routes"][0]["blind"] = True
        self.assert_no_proposal(rows(), cfg)
        self.assert_no_proposal(
            rows(), dict(plan(), routes=[{"origin": "S", "destination": "N", "turn": "Reverse"}])
        )
        self.assert_no_proposal(rows(), dict(plan(), max_travel_seconds=0.9))
        cfg = plan()
        cfg["gates"].append(gate("M", 0.5))
        self.assert_no_proposal(rows(), cfg)
        cfg["perspective"] = [[0, 0], [1, 0], [1, 1], [0, 1]]
        self.assert_no_proposal(rows(), cfg)
        cfg["gates"].pop()
        self.assertEqual(recount(cfg, rows())["quality"]["recovery_candidates"], 1)

    def test_incompatible_box_size_lateral_jump_and_unconfirmed_endpoint(self):
        data = rows()
        for _, _, _, b, _ in data[5:]:
            b[0], b[2] = 0.4, 0.6
        self.assert_no_proposal(data)
        data = rows()
        for _, _, _, b, _ in data[5:]:
            b[0], b[2] = 0.6, 0.7
        self.assert_no_proposal(data)
        data = rows()
        data[4] = (*data[4][:-1], False)
        self.assert_no_proposal(data)

    def test_overlapping_tracks_long_gaps_and_implausible_speed(self):
        data = rows()
        self.assert_no_proposal(
            [(f - 4, t - 420000, tid, b, c) if tid == 2 else (f, t, tid, b, c) for f, t, tid, b, c in data]
        )
        self.assert_no_proposal(rows(gap=1_500_001))
        self.assert_no_proposal(rows(gap=60_000))

    def test_dense_interruption_requires_bilateral_support_and_never_autocounts(self):
        def dense(gap, tid=2):
            # Two sets of eight measured positions along an unobstructed
            # linear continuation, with the middle missing for 1.6 s.
            left = [(i + 1, i * 100_000, 1, 0.25 + 0.02 * i) for i in range(8)]
            right = [(24 + i, 700_000 + gap + i * 100_000, tid, 0.67 + 0.02 * i) for i in range(8)]
            return [(f, t, k, [0.45, y - 0.10, 0.55, y], True) for f, t, k, y in left + right]

        rows = dense(1_600_000)
        result = recount(plan(), rows)
        self.assertEqual(result["quality"]["movements"], 0)
        self.assertEqual(result["quality"]["recovery_candidates"], 1)
        self.assert_no_proposal(rows[1:])
        self.assert_no_proposal(rows[:-1])
        self.assert_no_proposal(dense(2_000_001))
        self.assert_no_proposal(dense(1_600_000, tid=1))
        self.assert_no_proposal(
            [
                (f, t, k, [x + 0.06, y, u + 0.06, v], c) if k == 2 else (f, t, k, [x, y, u, v], c)
                for f, t, k, (x, y, u, v), c in rows
            ]
        )
        self.assert_no_proposal(sorted(rows + [(f, t, 3, b, c) for f, t, k, b, c in rows if k == 2]))

    def test_one_clipped_gate_can_support_only_a_review_link(self):
        def records(ys, start, tid):
            return [
                (i + start, (i + start) * 100_000, tid, [0.45, y - 0.1, 0.55, y], True)
                for i, y in enumerate(ys)
            ]

        entry = records([0.29, 0.297, 0.31, 0.325, 0.34, 0.36, 0.38, 0.4], 1, 1)
        exit = records([0.60, 0.62, 0.64, 0.66, 0.68, 0.71, 0.73, 0.75], 18, 2)
        result = recount(plan(), entry + exit)
        self.assertEqual(result["quality"]["movements"], 0)
        self.assertEqual(result["quality"]["recovery_candidates"], 1)
        self.assertEqual(result["events"][0]["clipped_gate"], "entry")
        self.assertEqual(result["events"][0]["entry_frame"], 3)
        self.assert_no_proposal(entry + records([0.60, 0.62, 0.64, 0.66, 0.68, 0.69, 0.703, 0.71], 18, 2))
        self.assert_no_proposal([(f, t, k, b, f != 2) for f, t, k, b, c in entry + exit])

    def test_stationary_gap_requires_same_identity(self):
        # A vehicle pauses between gates long enough to invalidate the normal replay.
        for tid in (1, 2):
            data = rows(tid, 600000)
            queued = [(f, 480000 + 40000 * (f - 5), 1, [0.45, 0.4, 0.55, 0.5], True) for f in range(6, 14)]
            resume = [
                (f, 1400000 + 40000 * (f - 14), tid, [0.45, 0.4, 0.55, 0.5], True) for f in range(14, 22)
            ]
            sequence = (
                data[:5] + queued + resume + [(f + 13, t + 720000, k, b, c) for f, t, k, b, c in data[5:]]
            )
            if tid == 1:
                self.assertEqual(recount(plan(), sequence)["quality"]["recovery_candidates"], 1)
                self.assert_no_proposal(
                    [(f, t + (900_001 if f >= 14 else 0), k, b, c) for f, t, k, b, c in sequence]
                )
                queued[3][3][0], queued[3][3][2] = 0.4, 0.6
                self.assert_no_proposal(sequence)
            else:
                self.assert_no_proposal(sequence)
