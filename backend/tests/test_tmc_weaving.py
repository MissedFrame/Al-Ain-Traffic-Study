"""Directed weaving checks on synthetic tracks, independently observed zeros and interrupted gates."""

from copy import deepcopy
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from openpyxl import load_workbook
from test_tmc_campaign import _movement, _project, _shift, _source
from test_tmc_reports import context, event, ref, rows
from traffic_api import tmc_engine, tmc_itc, tmc_reports
from traffic_api.hsr_project import clock_windows


def layout():
    return tmc_engine.validate_plan(dict(_movement(True), clock_verified=True))


def accepted(i, route, second=240):
    return event(i, second, route, decision="accept")


def workbook(plan, data, **updates):
    return load_workbook(BytesIO(tmc_reports.workbook(plan, data, context() | updates)))


class WeavingEvidence(TestCase):
    def test_staggered_entries_and_crossing_paths_keep_all_four_mappings(self):
        observations = []
        for i, (a, b) in enumerate(((0.27, 0.27), (0.27, 0.72), (0.72, 0.27), (0.72, 0.72))):
            for j, y in enumerate((0.04, 0.09, 0.19, 0.31, 0.43, 0.56, 0.68, 0.79, 0.91, 0.96)):
                fid = j + 1 + i * 2
                x = a + (b - a) * max(0, min(1, (y - 0.23) / 0.50))
                observations.append((fid, fid * 60000, i + 1, [x - 0.026, y - 0.038, x + 0.026, y], True))
        # Counterflow must not create a fifth movement.
        for fid, y in enumerate((0.96, 0.91, 0.79, 0.68, 0.56, 0.43, 0.31, 0.19, 0.09, 0.04), 1):
            observations.append((fid, fid * 60000, 5, [0.32, y - 0.038, 0.36, y], True))
        result = tmc_engine.recount(layout(), sorted(observations), sensitivity=True)
        pairs = [(e["track_id"], e["route_id"]) for e in result["events"] if e["kind"] == "movement"]
        self.assertEqual(pairs, [(1, "R001"), (2, "R002"), (3, "R003"), (4, "R004")])
        self.assertEqual(result["quality"]["wrong_direction:A"], 1)
        self.assertEqual(result["quality"]["wrong_direction:X"], 1)

    def test_each_side_keeps_its_own_markers_and_original_lane_flag(self):
        data = [
            accepted(1, "R001"),
            event(2, route="R003") | {"unstable": True, "lane_boundary": "both", "class_peer_count": 13},
            event(3, route="R002", kind="exception")
            | {
                "reason": "entry_without_exit",
                "origin": "A",
                "destination": "Y",
                "recovery": {"method": "split_track"},
            },
            event(4, route=None, kind="exception") | {"reason": "exit_without_entry", "destination": "Y"},
            event(5, route=None, kind="exception") | {"reason": "expired", "origin": "A"},
            event(6, route=None, kind="exception", decision="reject") | {"reason": "expired", "origin": "A"},
            event(7, route=None, kind="exception")
            | {"reason": "competing_entries", "origin": "A", "destination": "Y"},
        ]
        prior = deepcopy(data)
        result = tmc_reports.summary(layout(), data, context())
        self.assertEqual(result["total"], 2)
        gates = {(g["gate"], g["side"]): g for g in result["weaving_gates"]}
        self.assertEqual(gates["A", "entry"]["open"], 2)
        self.assertEqual(gates["Y", "exit"]["open"], 1)
        self.assertEqual(gates["X", "exit"]["paired"], 2)
        self.assertEqual(gates["X", "exit"]["reviewed"], 1)
        self.assertEqual(gates["X", "exit"]["sensitive"], 1)
        self.assertEqual(gates["B", "entry"]["sensitive"], 1)
        book = workbook(layout(), data)
        first, second, *_ = rows(book, "Event ledger")
        self.assertEqual(list(first)[-1], "lane_boundary")
        self.assertIsNone(first["lane_boundary"])
        self.assertEqual(second["lane_boundary"], "both")
        self.assertEqual(second["class_peer_count"], 13)
        self.assertEqual([r["Open markers"] for r in rows(book, "OD gate review")], [2, 0, 0, 1])
        self.assertEqual(data, prior)

    def test_quarter_and_arm_denominators_are_independent(self):
        p = layout()
        p["gates"].append(dict(p["gates"][0], name="A2", line=[0.1, 0.12, 0.45, 0.12]))
        p["routes"].append(dict(p["routes"][0], id="R005", origin="A2"))
        data = [
            accepted(1, "R001", 1049.999),
            accepted(2, "R005"),
            accepted(3, "R002"),
            accepted(4, "R004"),
            # The entry was in the previous quarter. The exit owns the count.
            accepted(5, "R002", 1050),
            event(6, 1051, route="R003"),
        ]
        matrix = rows(workbook(p, data), "OD matrix")
        a1, b1, a2, b2, a3, b3 = matrix[2:8]
        self.assertEqual([row["Origin total"] for row in (a1, b1, a2, b2, a3, b3)], [3, 1, 1, 1, 0, 0])
        self.assertAlmostEqual(a1["Share X"], 2 / 3)
        self.assertAlmostEqual(a1["Share Y"], 1 / 3)
        self.assertEqual(b1["Share X"], 0)
        self.assertEqual(b1["Share Y"], 1)
        self.assertEqual(a2["Share Y"], 1)
        self.assertEqual(b2["Split check"], "pending journeys")
        self.assertIsNone(b2["Share Y"])
        self.assertIsNone(a3["Share X"])
        self.assertEqual(a3["Split check"], "zero origin")

    def test_same_route_totals_can_hide_swapped_exits(self):
        data = [accepted(1, "R002", 240), accepted(2, "R001", 260)]
        refs = [ref(accepted(1, "R001", 240)), ref(accepted(2, "R002", 260))]
        score = tmc_reports.score(layout(), data, context(), refs, 200)
        self.assertEqual(score["possible_wrong_routes"], 2)
        self.assertEqual(score["absolute_error"], 0)
        row = rows(workbook(layout(), data, validation=score), "OD matrix")[2]
        self.assertEqual(row["Origin total"], 2)
        self.assertEqual(row["Split check"], "journey conflict")
        self.assertIsNone(row["Share X"])

    def test_blind_exit_is_unmeasured(self):
        p = layout()
        for r in p["routes"]:
            r["blind"] = r["destination"] == "Y"
        book = workbook(p, [accepted(1, "R001")])
        row = rows(book, "OD matrix")[2]
        self.assertIsNone(row["Origin total"])
        self.assertIsNone(row["Share X"])
        self.assertIsNone(rows(book, "OD gate review")[-1]["Draft pairs"])


class IndependentWeavingCheck(TestCase):
    def setUp(self):
        self.plan = layout()
        self.stamp = "2027-01-12T06:00:00+04:00"
        self.site = SimpleNamespace(id="F09-TMC-1")
        self.refs = [
            SimpleNamespace(
                location_id=self.site.id,
                start_local=self.stamp,
                origin=r["origin"],
                destination=r["destination"],
                count=int(i == 0),
                blind=False,
                reviewer="test observer",
                reference="survey sheet 2",
            )
            for i, r in enumerate(self.plan["routes"])
        ]
        self.events = [accepted(1, "R001") | {"origin": "A", "destination": "X"}]

    def issue(self):
        project = SimpleNamespace(itc=SimpleNamespace(od_reference="synthetic"), od_review=self.refs)
        return tmc_itc._od_issue(project, self.site, self.plan, {self.stamp}, self.events)

    def test_only_this_site_and_exit_quarter_apply(self):
        other = deepcopy(self.refs[0])
        other.origin, other.destination = "X", "A"
        other.start_local = "2027-01-12T06:15:00+04:00"
        self.refs.append(other)
        self.assertIsNone(self.issue())
        other.start_local = self.stamp
        other.location_id = "F09-TMC-2"
        self.assertIsNone(self.issue())
        other.location_id = self.site.id
        self.assertIn("Unmapped OD reference", self.issue())

    def test_observed_zero_is_required_and_distinct_from_blind(self):
        self.assertIsNone(self.issue())
        self.refs[-1].blind = True
        self.assertIn("blind", self.issue())
        self.refs.pop()
        self.assertIn("Missing independent count", self.issue())

    def test_gate_counts_cannot_cancel_a_direction_conflict(self):
        self.events[0]["route_id"] = "R002"
        self.assertIn("disagrees", self.issue())
        self.events[0]["route_id"] = "R001"
        self.plan["gates"][0]["role"] = "exit"
        self.assertIn("directions", self.issue())

    def test_parallel_gates_cannot_create_an_extra_exit_choice(self):
        self.plan["gates"][-1]["arm"] = "X"
        self.assertIn("two distinct exit arms", self.issue())

    def test_spelling_variants_and_unused_gates_are_not_extra_arms(self):
        self.plan["gates"][-1]["arm"] = "x"
        self.assertIn("spelling", self.issue())
        self.plan = layout()
        self.plan["gates"].append(dict(self.plan["gates"][0], name="Branch"))
        self.assertIn("without a route", self.issue())


class ScheduledWeavingCheck(TestCase):
    """End-to-end scheduled replay with synthetic geometry, declared observations and classes."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.project, self.config = _project(self.home)
        self.select(-2)

    def select(self, index, shift=0):
        self.site, self.camera = self.project.sites[index], self.config.cameras[index]
        self.window = list(clock_windows(self.project, self.site, self.camera))[shift]
        self.doc = _shift(self.home, self.site, self.camera, self.window)

    def assess(self):
        (self.home / "hsr.json").write_text(self.project.model_dump_json(), encoding="utf-8")
        return tmc_itc.assessment(self.home, self.doc, self.doc["events"], _source(self.camera, self.window))

    def book(self, result):
        return workbook(self.doc["plan"], self.doc["events"], **dict(self.doc["context"], itc=result))

    def test_each_carriageway_has_separate_scheduled_evidence_and_class_totals(self):
        for idx, shift, site, period in ((-2, 0, "TMC-7", "AM"), (-1, 5, "TMC-8", "PM")):
            self.select(idx, shift)
            result = self.assess()
            self.assertEqual(result["status"], "review")
            self.assertEqual(len(result["od_observations"]), 48)
            self.assertEqual(sum(r["count"] == 0 for r in result["od_observations"]), 6)
            self.assertFalse(any("reviewer" in r for r in result["od_observations"]))
            book = self.book(result)
            splits = rows(book, "OD splits")
            self.assertEqual(len(splits), 72 * 4)
            observed = [r for r in splits if r["Coverage"] == "complete"]
            self.assertEqual(len(observed), 48)
            self.assertEqual(observed[0]["Start"], self.window.start.isoformat())
            self.assertEqual(observed[0]["TTM site"], site)
            self.assertEqual(observed[0]["Period"], period)
            self.assertTrue(all(r["Difference"] == 0 for r in observed))
            for r in observed:
                self.assertEqual(r["Independent"], r["Total"])
                self.assertEqual(sum(v for k, v in r.items() if k.startswith("class_")), r["Total"])
            zero = observed[1]
            self.assertEqual((zero["Entry gate"], zero["Exit gate"]), ("A", "Y"))
            self.assertEqual((zero["Independent"], zero["Share"], zero["class_BUS"]), (0, 0, 0))
            self.assertEqual(observed[5]["class_BUS"], 1)
            self.assertEqual(observed[5]["Share"], 0.5)
            missing = next(r for r in splits if r["Coverage"] == "missing")
            for k in ("Total", "Independent", "Difference", "Share", "class_CAR", "class_UNKNOWN"):
                self.assertIsNone(missing[k])
            matrix = [r for r in rows(book, "OD matrix") if r["Coverage"] == "complete"]
            self.assertEqual(len(matrix), 24)
            self.assertTrue(all(r["TTM site"] == site for r in matrix))
            self.assertTrue(all(r["Share X"] + r["Share Y"] == 1 for r in matrix))

    def test_missing_blind_placeholder_and_disputed_observations_never_create_a_split(self):
        # Check a draft against changing evidence before a seal is taken.
        self.doc["context"].pop("itc_binding")
        self.doc["status"] = "review"
        refs = self.project.od_review
        refs[0].count = 3
        refs[1].reference = "To be confirmed"
        refs[2].blind = True
        refs[2].count = None
        refs.pop(5)
        result = self.assess()
        self.assertFalse(next(c["ok"] for c in result["checks"] if c["key"] == "od"))
        splits = rows(self.book(result), "OD splits")
        self.assertTrue(all(r["Share"] is None for r in splits))
        self.assertEqual(splits[0]["Independent"], 3)
        self.assertEqual(splits[0]["Difference"], -2)
        self.assertEqual(splits[0]["Count check"], "different")
        for i in (1, 5):
            self.assertIsNone(splits[i]["Independent"])
            self.assertIsNone(splits[i]["Difference"])
            self.assertEqual(splits[i]["Count check"], "missing")
        self.assertEqual(splits[2]["Count check"], "blind")
        self.assertIsNone(splits[2]["Total"])
        self.assertIsNone(splits[2]["class_VAN"])
        self.assertIsNone(splits[3]["Origin total"])

    def test_a_valid_od_cell_cannot_clear_a_conflicted_incomplete_or_unknown_shift(self):
        old = deepcopy(self.doc)
        for field, key, value in (
            ("validation", "possible_wrong_routes", 2),
            ("validation", "class_wrong", 1),
            ("validation", "absolute_error", None),
            ("validation", "predicted", 1),
            ("validation", "bin_basis", "session elapsed exit"),
            ("summary", "unknown", 1),
            ("summary", "quarters", old["summary"]["quarters"][:-2]),
        ):
            self.doc = deepcopy(old)
            self.doc[field][key] = value
            result = self.assess()
            self.assertFalse(next(c["ok"] for c in result["checks"] if c["key"] == "od"))
            self.assertEqual(result["status"], "held")

    def test_evidence_revision_invalidates_frozen_counts_without_reusing_reference_cells(self):
        self.project.od_review[0].reference = "replacement drawing"
        result = self.assess()
        self.assertEqual(result["od_observations"], [])
        self.assertEqual(result["covered_quarters"], 0)
        self.assertFalse(next(c["ok"] for c in result["checks"] if c["key"] == "od"))

    def test_duplicate_coordinates_and_placeholder_approvals_are_held(self):
        first = self.project.sites[0]
        first.latitude, first.longitude = self.site.latitude, self.site.longitude
        issues = tmc_itc.register_issues(self.project)
        self.assertIn("ttm_" + first.id, issues)
        self.assertIn("ttm_" + self.site.id, issues)
        self.assertEqual(self.assess()["covered_quarters"], 0)
        first.latitude, first.longitude = 24.01, 54.01
        self.project.itc.dates_reference = "Pending approval"
        self.project.mapping.approval_reference = "T.B.D."
        result = self.assess()
        failed = {c["key"] for c in result["checks"] if not c["ok"]}
        self.assertTrue({"calendar", "mapping", "od", "evidence"} <= failed)
        self.assertEqual(result["mapping"], {})
        self.assertEqual(result["covered_quarters"], 0)

    def test_placeholder_shift_log_and_class_regrouping_require_real_references(self):
        log = next(r for r in self.project.itc.field_logs if r.location_id == self.site.id)
        log.reference = "TBC"
        self.project.mapping.video_classes["VAN"] = "CAR"
        self.project.itc.variation_reference = "not provided"
        result = self.assess()
        failed = {c["key"] for c in result["checks"] if not c["ok"]}
        self.assertTrue({"mapping", "od", "evidence"} <= failed)
        self.assertEqual(result["mapping"], {})

    def test_unconfirmed_optional_weekend_applies_to_adr_only(self):
        self.project.adr_weekend = [date(2027, 1, 16)]
        self.project.weekend_reference = "N/A"
        self.assertTrue(next(c["ok"] for c in self.assess()["checks"] if c["key"] == "calendar"))
        self.select(0)
        self.assertFalse(next(c["ok"] for c in self.assess()["checks"] if c["key"] == "calendar"))
