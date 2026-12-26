"""Retrospective evidence comparisons and coverage-aware report tests. No live sources."""

from copy import deepcopy
from datetime import datetime, timedelta
from io import BytesIO
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from traffic_api import tmc_reports as tmc


def plan():
    gates = [
        dict(name=name, line=line, arm=arm, role=role, enter_direction=sign)
        for name, line, arm, role, sign in [
            ("N1", [0.1, 0.3, 0.5, 0.3], "North", "entry", "negative_to_positive"),
            ("N2", [0.51, 0.3, 0.9, 0.3], "North", "entry", "negative_to_positive"),
            ("E", [0.8, 0.4, 0.8, 0.6], "East", "exit", "negative_to_positive"),
            ("S", [0.1, 0.7, 0.9, 0.7], "South", "exit", "positive_to_negative"),
        ]
    ]
    routes = [
        dict(id=rid, origin=a, destination=b, turn=turn, blind=False)
        for rid, a, b, turn in [
            ("r1", "N1", "S", "Through"),
            ("r2", "N2", "E", "Left"),
            ("r3", "N2", "S", "Through"),
        ]
    ]
    return dict(
        kind="turning",
        gates=gates,
        routes=routes,
        max_travel_seconds=120,
        clock_offset_ms=-300,
        clock_verified=True,
    )


START = datetime.fromisoformat("2027-01-12T05:57:30+04:00")


def context():
    end = START + timedelta(hours=3, minutes=3)
    return dict(
        camera_id="cam22",
        shift_id="early",
        source_id="src",
        job_id="trial",
        revision=4,
        frozen=True,
        start=START.isoformat(),
        end=end.isoformat(),
        continuous=True,
        clock_verified=True,
        sessions=["abc"],
        session_durations_us={"abc": 10_980_000_000},
        session_starts={"abc": START.isoformat()},
        duration_us=10_980_000_000,
    )


def event(i, seconds=240, route="r1", *, vehicle_class="CAR", decision="pending", kind="movement"):
    usec = round(seconds * 1_000_000)
    return dict(
        id=str(i),
        track_id=i,
        ordinal=1,
        session_id="abc",
        route_id=route,
        vehicle_class=vehicle_class,
        kind=kind,
        decision=decision,
        entry_us=usec - 1_000_000,
        exit_us=usec,
        exit_time=(START + timedelta(microseconds=usec)).isoformat(),
    )


def ref(e):
    return {k: e[k] for k in ["route_id", "session_id", "entry_us", "exit_us", "vehicle_class"]}


def rows(book, name):
    header, *data = list(book[name].values)
    return [dict(zip(header, row)) for row in data]


class Reporting(unittest.TestCase):
    def test_split_links_preserve_class_disagreement_without_counting(self):
        from traffic_api.tmc_source import _recovery_classes

        suggestion = event(4, kind="exception")
        suggestion["recovery"] = dict(
            method="split_track", entry_track_id=4, exit_track_id=8, exit_ordinal=1, gap_us=275000
        )
        companion = event(8, kind="exception", vehicle_class="BUS")
        companion["recovery_partner"] = dict(entry_track_id=4, entry_ordinal=1)
        _recovery_classes(suggestion, {("abc", 8): companion})
        self.assertEqual(suggestion["vehicle_class"], "UNKNOWN")
        self.assertTrue(suggestion["class_conflict"])
        self.assertEqual(companion["vehicle_class"], "BUS")
        book = load_workbook(BytesIO(tmc.workbook(plan(), [suggestion, companion], context())))
        link, partner = rows(book, "Event ledger")
        self.assertFalse(link["Included"] or partner["Included"])
        self.assertEqual(link["recovery_gap_us"], 275000)
        self.assertEqual(link["recovery_exit_track_id"], 8)
        self.assertEqual(link["recovery_entry_class"], "CAR")
        self.assertEqual(link["recovery_exit_class"], "BUS")
        self.assertEqual(partner["recovery_partner_entry_track_id"], 4)

    def test_provisional_counts_idempotent_review_and_unknowns(self):
        events = [
            event(1),
            event(2, decision="accept", vehicle_class="3W"),
            event(3, decision="reject"),
            event(4, kind="exception", route=None),
            event(5, kind="exception", decision="accept", route="r2", vehicle_class="BUS"),
        ]
        copy = deepcopy(events)
        result = tmc.summary(plan(), events, context())
        self.assertEqual(events, copy)
        self.assertEqual(
            [result[k] for k in ("total", "pending", "exceptions", "rejected", "unknown")], [3, 1, 1, 1, 1]
        )
        self.assertEqual([r["total"] for r in result["counts"]], [2, 1, 0])
        self.assertEqual(result["counts"][0]["classes"]["UNKNOWN"], 1)
        self.assertEqual(result["counts"][1]["approach"], "North")
        self.assertEqual(result["counts"][1]["departure"], "East")
        with self.assertRaises(ValueError):
            tmc.summary(plan(), events + [events[0]], context())

    def test_exit_ownership_exact_microsecond_and_hour(self):
        events = [event(1, 1049.999999), event(2, 1050), event(3, 1050.000001)]
        result = tmc.summary(plan(), events, context())
        self.assertEqual([q["total"] for q in result["quarters"][:4]], [None, 1, 2, 0])
        self.assertEqual(result["quarters"][2]["start"], "2027-01-12T06:15:00+04:00")
        self.assertEqual(result["hours"][1]["total"], 3)
        self.assertEqual(result["hours"][2]["total"], 0)
        self.assertEqual(result["peak"]["start"], "2027-01-12T06:00:00+04:00")

    def test_one_junction_peak_all_movements(self):
        events = [event(i, 150 + 900 * (1 + i // 10) + 30, "r1" if i % 10 else "r2") for i in range(40)]
        result = tmc.summary(plan(), events, context())
        self.assertEqual(result["peak"]["start"], "2027-01-12T06:15:00+04:00")
        self.assertEqual(result["peak"]["total"], 40)
        book = load_workbook(BytesIO(tmc.workbook(plan(), events, context())))
        peaks = rows(book, "Peak hours")
        self.assertEqual([r["Total"] for r in peaks], [40, 40, 36, 4, 0])
        self.assertEqual({r["Start"] for r in peaks}, {result["peak"]["start"]})
        self.assertEqual(
            len(
                [
                    r
                    for r in rows(book, "Rolling 60 min")
                    if r["Total"] is not None and r["Level"] == "Junction"
                ]
            ),
            9,
        )
        self.assertEqual(len(book["Movement plan"]._images), 1)
        self.assertEqual(len(rows(book, "Event ledger")), len(events))

    def test_blank_incomplete_vs_observed_zero_and_unverified(self):
        for override in [
            {"continuous": False},
            {"start": "2027-01-12T05:59:00+04:00"},
            {"end": "2027-01-12T08:59:59+04:00"},
        ]:
            self.assertIsNone(tmc.summary(plan(), [], context() | override)["peak"])
        p = plan()
        p["routes"][1]["blind"] = True
        result = tmc.summary(p, [], context())
        self.assertIsNone(result["peak"])
        self.assertEqual(result["coverage"], "blind")
        self.assertTrue(all(q["total"] is None for q in result["quarters"]))
        result = tmc.summary(plan(), [event(1)], context() | {"clock_verified": False})
        self.assertEqual(result["coverage"], "unverified")
        self.assertIsNone(result["peak"])
        self.assertIsNone(result["quarters"][0]["total"])
        self.assertEqual(result["quarters"][0]["candidates"], 1)
        self.assertEqual(result["quarters"][0]["start"], "+00:00:00")

    def test_unverified_shifts_and_weaving_workbook(self):
        p = plan() | {"kind": "weaving", "perspective": [[0, 0], [1, 0], [1, 1], [0, 1]]}
        e = event(1) | {"note": "=2+2", "entry_clip": {"index": 6, "seq": 11}, "reviewer": "someone"}
        ctx = context() | {"clock_verified": False}
        ctx["validation"] = tmc.score(p, [e], ctx, [ref(e)], 500)
        book = load_workbook(BytesIO(tmc.workbook(p, [e], ctx)))
        headers = [cell.value for cell in book["Event ledger"][1]]
        self.assertNotIn("exit_time", headers)
        self.assertIn("OD splits", book.sheetnames)
        self.assertTrue(all(r["Share"] is None for r in rows(book, "OD splits")))
        self.assertEqual(len(rows(book, "Perspective")), 4)
        self.assertEqual(book["Event ledger"].cell(2, headers.index("note") + 1).data_type, "s")
        self.assertEqual(rows(book, "Event ledger")[0]["entry_clip_index"], 6)
        self.assertEqual(rows(book, "Check by movement")[0]["matched"], 1)

    def test_critical_invalid_accepted_event(self):
        with self.assertRaises(ValueError):
            tmc.summary(plan(), [event(1, kind="exception", route=None, decision="accept")], context())

    def test_ledger_preserves_recovery_and_vehicle_proposal_after_review(self):
        proposal = dict(
            recovered="exit",
            field_vehicle_class="UNKNOWN",
            class_method="uvh_passenger_consensus_v1",
            class_proposal="CAR",
            class_support=18,
            class_views=20,
            class_native_votes='{"SUV":18,"Two-wheeler":2}',
            class_field_track=99,
            class_matched_frames=31,
            class_observed_frames=32,
        )
        reviewed = event(1, vehicle_class="BUS", decision="accept") | proposal
        book = load_workbook(BytesIO(tmc.workbook(plan(), [reviewed, event(2)], context())))
        first, second = rows(book, "Event ledger")
        self.assertEqual(first["vehicle_class"], "BUS")
        self.assertEqual(list(first)[-len(proposal) :], list(proposal))
        for key, value in proposal.items():
            self.assertEqual(first[key], value)
            self.assertIsNone(second[key])

    def test_multiword_id_collisions_and_nonprinting_notes(self):
        p = plan()
        p["routes"][0].update(id="A B", turn="C")
        p["routes"][1].update(id="A", turn="B C")
        e = event(1, route="A B") | {"note": "damaged\u0000text"}
        book = load_workbook(BytesIO(tmc.workbook(p, [e], context())))
        self.assertEqual(len(rows(book, "Movement plan")), 3)
        self.assertEqual([r["Candidates"] for r in rows(book, "Route totals")], [1, 0, 0])
        self.assertEqual(rows(book, "Event ledger")[0]["note"], "damaged\ufffdtext")


class HsrDraft(unittest.TestCase):
    @staticmethod
    def assessment(kind="turning"):
        opening = START + timedelta(seconds=150)
        return dict(
            status="held",
            project_id="simulation",
            site=dict(
                id="F09-TMC-1",
                reference="TMC-7",
                section="1B3",
                kind=kind,
                easting=298924.02,
                northing=2750350.43,
                confirmed=True,
                crs="test CRS",
                confirmation="test note",
            )
            if kind == "weaving"
            else dict(
                id="F01-TMC-1",
                reference="TMC-1",
                section="1A1",
                kind=kind,
                easting=236068.94,
                northing=2712031.27,
                confirmed=True,
                crs="test CRS",
                confirmation="test note",
            ),
            dates=["2027-01-12", "2027-01-13"],
            expected_quarters=72,
            covered_quarters=12,
            eligible_starts=[(opening + i * tmc.QUARTER).isoformat() for i in range(12)],
            checks=[dict(key="evidence", label="Evidence", ok=False, detail="=unsafe()")],
            mapping={code: ("Light" if code in ("CAR", "VAN") else code) for code in tmc.DETAILED_CLASSES},
        )

    def test_project_grid_preserves_mapped_counts_and_blanks_across_both_days(self):
        data = [
            event(1, 120),
            event(2, 150),
            event(3, 180, vehicle_class="VAN"),
            event(4, 200, vehicle_class="UNKNOWN"),
            event(5, 10950),
        ]
        ctx = context() | {"itc": self.assessment(), "clips": [{"sha": "7" * 64, "frames": 3}]}
        book = load_workbook(BytesIO(tmc.workbook(plan(), data, ctx)))
        self.assertEqual(rows(book, "Movement plan")[0]["Location"], "TMC-1")
        self.assertEqual(rows(book, "Video inventory")[0]["sha"], "7" * 64)
        checks = rows(book, "Scope checks")
        self.assertEqual(next(r for r in checks if r["Item"] == "easting")["Details"], 236068.94)
        self.assertEqual(next(r for r in checks if r["Item"] == "Coordinate system")["Details"], "test CRS")
        self.assertEqual(next(r for r in checks if r["Item"] == "Location evidence")["Details"], "test note")
        self.assertFalse(any(c.data_type == "f" for sh in book for row in sh for c in row))
        quarters = rows(book, "HSR 15 min")
        junction = [r for r in quarters if r["Level"] == "Junction"]
        self.assertEqual(len(junction), 72)
        self.assertEqual(sum(r["Level"] == "Movement" for r in quarters), 3 * 72)
        self.assertEqual(junction[0]["Status"], "held")
        self.assertEqual(junction[0]["Start"], "2027-01-12T06:00:00+04:00")
        self.assertEqual(junction[-1]["Start"], "2027-01-13T19:45:00+04:00")
        self.assertEqual([r["Total"] for r in junction], [3] + [0] * 11 + [None] * 60)
        self.assertEqual(junction[0]["class_Light"], 2)
        self.assertEqual(junction[0]["class_UNKNOWN"], 1)
        self.assertEqual(junction[1]["class_Light"], 0)
        self.assertEqual(junction[12]["Coverage"], "missing")
        self.assertIsNone(junction[12]["class_Light"])
        self.assertEqual(rows(book, "HSR hourly")[0]["Total"], 3)
        peaks = [r for r in rows(book, "HSR peaks") if r["Level"] == "Junction"]
        self.assertEqual([r["Total"] for r in peaks], [3] + [None] * 5)
        self.assertEqual(sum(r["Candidates"] for r in rows(book, "Route totals")), 5)

    def test_one_held_quarter_empties_its_hour_and_the_whole_peak_search(self):
        profile = self.assessment()
        profile["eligible_starts"].pop()
        book = load_workbook(BytesIO(tmc.workbook(plan(), [event(1)], context() | {"itc": profile})))
        hours = [r for r in rows(book, "HSR hourly") if r["Level"] == "Junction"]
        self.assertEqual([r["Total"] for r in hours[:3]], [1, 0, None])
        self.assertEqual(hours[2]["Coverage"], "held")
        self.assertTrue(all(r["Start"] is None and r["Total"] is None for r in rows(book, "HSR peaks")))
        self.assertEqual(rows(book, "Peak hours")[0]["Total"], 1)  # Recording coverage is separate.

    def test_unlinked_calendar_and_wrong_mapping_cannot_be_mistaken_for_counts(self):
        profile = self.assessment()
        book = load_workbook(BytesIO(tmc.workbook(plan(), [], context() | {"itc": profile | {"site": None}})))
        self.assertNotIn("HSR 15 min", book.sheetnames)
        self.assertTrue(any(r["Result"] == "held" for r in rows(book, "Scope checks")))
        for change, flags, reason in (
            ({"site": profile["site"] | {"confirmed": False}}, {}, "provisional"),
            ({"mapping": {}}, {}, "unmapped"),
            ({"mapping": profile["mapping"] | {"UNKNOWN": "Light"}}, {}, "unmapped"),
            ({"site": self.assessment("weaving")["site"]}, {}, "site mismatch"),
            ({}, {"clock_verified": False}, "unverified"),
        ):
            with self.subTest(reason=reason):
                scope = tmc._Scope(tmc._Report(plan(), [event(1)], context() | flags), profile | change)
                first = next(scope.rows("quarter"))
                self.assertEqual(first[5], "2027-01-12T06:00:00+04:00")
                self.assertEqual(first[11:13], [reason, None])

    def test_weaving_origin_distribution_merges_parallel_gates_and_marks_off_shift(self):
        p = plan() | {"kind": "weaving"}
        data = [event(1), event(2, route="r2"), event(3, route="r3")]
        ctx = context() | {"itc": self.assessment("weaving")}
        ctx["itc"]["checks"].append(dict(key="od", label="Weaving check", ok=True, detail="Checked"))
        book = load_workbook(BytesIO(tmc.workbook(p, data, ctx)))
        matrix = rows(book, "OD matrix")
        self.assertEqual(len(matrix), 72)
        self.assertEqual(matrix[0]["Origin total"], 3)
        self.assertEqual(matrix[0]["Count South"], 2)
        self.assertAlmostEqual(matrix[0]["Share South"], 2 / 3)
        self.assertAlmostEqual(matrix[0]["Share East"], 1 / 3)
        self.assertEqual(matrix[1]["Count South"], 0)
        self.assertIsNone(matrix[1]["Share South"])
        self.assertIsNone(matrix[12]["Count South"])

    def test_weaving_draft_with_no_matching_independent_check_omits_percentages(self):
        p = plan() | {"kind": "weaving"}
        ctx = context() | {"itc": self.assessment("weaving")}
        book = load_workbook(BytesIO(tmc.workbook(p, [event(1)], ctx)))
        matrix = rows(book, "OD matrix")[0]
        self.assertEqual(matrix["Count South"], 1)
        self.assertEqual(matrix["Split check"], "OD review held")
        self.assertIsNone(matrix["Share South"])

    def test_event_ledger_preserves_contents_and_headings_across_sheet_limit(self):
        with patch.object(tmc, "_LEDGER_ROWS", 2):
            for count in (0, 2, 3):
                events = [event(i) for i in range(count)]
                book = load_workbook(BytesIO(tmc.workbook(plan(), events, context())))
                sheets = [name for name in book.sheetnames if name.startswith("Event ledger")]
                self.assertEqual(len(sheets), 2 if count == 3 else 1)
                self.assertEqual(
                    [r["id"] for name in sheets for r in rows(book, name)], [e["id"] for e in events]
                )

    def test_ambiguous_figure_reference_needs_confirmed_coordinates_before_assignment(self):
        metadata = self.assessment("weaving")
        metadata["site"].update(confirmed=False, crs=None, confirmation=None)
        metadata.update(status="review", source_files={"reference": "a" * 64})
        ctx = context() | {"itc": metadata}
        book = load_workbook(BytesIO(tmc.workbook(plan() | {"kind": "weaving"}, [event(1)], ctx)))
        self.assertIn("provisional", rows(book, "Movement plan")[0]["Location"])
        self.assertIsNone(rows(book, "HSR 15 min")[0]["Total"])
        self.assertEqual(rows(book, "HSR 15 min")[0]["Status"], "held")
        self.assertEqual(rows(book, "OD matrix")[0]["Coverage"], "provisional")
        checks = rows(book, "Scope checks")
        self.assertEqual(next(r for r in checks if r["Item"] == "Coordinate system")["Result"], "unverified")
        self.assertEqual(
            next(r for r in checks if r["Item"] == "reference" and r["Key"] == "source")["Details"], "a" * 64
        )

    def test_weaving_with_one_exit_or_unresolved_gate_cannot_claim_a_split(self):
        p = plan() | {"kind": "weaving"}
        for routes, events, reason in (
            ([p["routes"][0], p["routes"][2]], [event(1)], "single exit"),
            (p["routes"], [event(1), event(2, kind="exception")], "open exceptions"),
        ):
            book = load_workbook(BytesIO(tmc.workbook(p | {"routes": routes}, events, context())))
            for title in ("OD splits", "OD matrix"):
                visible = [r for r in rows(book, title) if r["Origin total"]]
                self.assertTrue(visible)
                self.assertEqual(visible[0]["Split check"], reason)
                self.assertTrue(
                    all(v is None for r in visible for k, v in r.items() if k.startswith("Share"))
                )

    def test_blind_route_never_displays_a_measured_zero(self):
        p = plan()
        p["routes"][1]["blind"] = True
        book = load_workbook(BytesIO(tmc.workbook(p, [], context() | {"itc": self.assessment()})))
        self.assertIsNone(rows(book, "Route totals")[1]["Candidates"])
        self.assertIsNone(rows(book, "All candidates")[0]["Candidates"])
        self.assertTrue(all(r["Total"] is None for r in rows(book, "HSR 15 min")))
        self.assertEqual(rows(book, "Route totals")[0]["Candidates"], 0)


class IndependentComparison(unittest.TestCase):
    def test_two_wrong_movements_can_leave_all_totals_intact(self):
        reference = [ref(event(1, 240, "r1")), ref(event(2, 260, "r2"))]
        predictions = [event(1, 240, "r2"), event(2, 260, "r1")]
        result = tmc.score(plan(), predictions, context(), reference, 500)
        self.assertEqual(result["matched"], 0)
        self.assertEqual((result["precision"], result["recall"], result["wape"]), (0, 0, 0))
        self.assertEqual((result["missed"], result["extra"], result["possible_wrong_routes"]), (2, 2, 2))
        self.assertEqual(result["wrong_examples"][0]["reference"], "r1")

    def test_assignment_maximizes_matches_before_timing(self):
        # The first reference can take either prediction, the second only the first.
        references = [ref(event(1, 240.1)), ref(event(2, 239.9))]
        result = tmc.score(plan(), [event(1, 240), event(2, 240.3)], context(), references, 250)
        self.assertEqual(result["matched"], 2)
        self.assertEqual(result["ambiguous"], 2)

    def test_class_and_quarter_are_scored_after_record_linkage(self):
        expected = [ref(event(1, 1049.999999)), ref(event(2, 1300)), ref(event(3, 1700))]
        predicted = [
            event(1, 1050, vehicle_class="BUS"),
            event(2, 1300),
            event(3, 1700, vehicle_class="UNKNOWN"),
        ]
        result = tmc.score(plan(), predicted, context(), expected, 1)
        self.assertEqual(result["matched"], 3)
        self.assertEqual(result["quarter_shifts"], 1)
        self.assertAlmostEqual(result["wape"], 2 / 3)
        self.assertEqual(
            (result["class_correct"], result["class_wrong"], result["class_unresolved"]), (1, 1, 1)
        )
        self.assertEqual(sum(p["total"] for p in result["class_confusion"]), 3)

    def test_rejected_exception_and_unreviewed_movement_match_reporting(self):
        e = event(1)
        events = [
            e,
            event(2, kind="exception"),
            event(3, decision="reject"),
            event(4, kind="exception", decision="accept"),
        ]
        report = tmc.score(plan(), events, context(), [ref(e)], 0)
        self.assertEqual(report["predicted"], tmc.summary(plan(), events, context())["total"])
        self.assertEqual((report["precision"], report["recall"], report["extra"]), (0.5, 1, 1))

    def test_tolerance_is_inclusive_on_both_gates_and_cannot_cross_sessions(self):
        e = event(1)
        ctx = context() | {"sessions": ["abc", "other"]}
        for key in ("entry_us", "exit_us"):
            for delta, n in [(500_000, 1), (500_001, 0)]:
                r = ref(e) | {key: e[key] + delta}
                self.assertEqual(tmc.score(plan(), [e], ctx, [r], 500)["matched"], n)
        r = ref(e) | {"session_id": "other"}
        self.assertEqual(tmc.score(plan(), [e], ctx, [r], 500)["matched"], 0)

    def test_invalid_references_and_zero_denominators(self):
        for key, value in [
            ("session_id", "xyz"),
            ("entry_us", True),
            ("vehicle_class", "LV"),
            ("route_id", "unknown"),
            ("exit_us", 10_980_000_001),
            ("entry_us", -1),
            ("unexpected", 1),
            ("exit_us", 0),
            ("entry_us", 0.123),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                tmc.score(plan(), [], context(), [ref(event(1)) | {key: value}], 500)
        for tol in [0.5, True, -1, 5001]:
            with self.assertRaises(ValueError):
                tmc.score(plan(), [], context(), [], tol)
        empty = tmc.score(plan(), [], context(), [], 500)
        self.assertEqual((empty["precision"], empty["recall"], empty["wape"]), (None, None, None))


if __name__ == "__main__":
    unittest.main()
