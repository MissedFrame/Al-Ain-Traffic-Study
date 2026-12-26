"""Synthetic, independent reference and event-link fixtures for the offline scorer."""

from collections import Counter
from contextlib import redirect_stdout
import csv
import hashlib
import io
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
import warnings
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
MODULE = runpy.run_path(str(ROOT / "scripts/field-score.py"))
FWD, REV = MODULE["DIRECTIONS"]
CAM, SHIFT = "cam03", "shift-42"
T = "2026-08-21T08:00:00+00:00"
LOCAL = "2026-08-21T12:00:00+04:00"


def encode(columns, rows):
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(columns)
    writer.writerows(rows)
    return out.getvalue().encode("utf-8")


class FieldScorerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.package, self.ref, self.links = (
            self.folder / name for name in ("shift.zip", "ref.csv", "links.csv")
        )
        # All timestamps deliberately coincide. Only the declared links can resolve identity.
        self.refs = [
            [CAM, SHIFT, "truck", T, FWD, "HV"],
            [CAM, SHIFT, "bike", T, REV, "MC"],
            [CAM, SHIFT, "unclear", T, FWD, "UNKNOWN"],
            [CAM, SHIFT, "van", T, FWD, "MV"],
            [CAM, SHIFT, "miss", T, FWD, "LV"],
            [CAM, SHIFT, "heavy2", T, REV, "HV"],
        ]
        self.events = []
        self.matches = []

        def event(track, rid, relation, automatic, manual=None, direction=FWD, index=1):
            self.events.append(
                [
                    CAM,
                    SHIFT,
                    "session",
                    track,
                    index,
                    T,
                    direction,
                    "epoch",
                    0,
                    "live",
                    automatic,
                    manual or automatic,
                    int(manual is not None),
                    LOCAL,
                ]
            )
            self.matches.append([CAM, SHIFT, "session", track, index, rid, relation])

        event(1, "truck", "primary", "HV")
        event(1, "truck", "duplicate", "HV", index=2)
        event(2, "", "spurious", "LV")
        event(3, "bike", "primary", "UNKNOWN", "MC")
        event(4, "unclear", "primary", "MV")
        event(5, "van", "primary", "LV", "MV")
        event(6, "heavy2", "primary", "UNKNOWN", direction=REV)
        self.flags = dict(camera=CAM, shift=SHIFT, complete_independent_reference=True)

    def write(self, *, alter=None, payload=None, duplicate_entry=False):
        data = encode(MODULE["EVENTS"], self.events)
        manifest = dict(
            schema_version=1,
            scope=dict(
                camera_id=CAM,
                shift_id=SHIFT,
                start_utc=T,
                end_utc="2026-08-21T09:00:00+00:00",
                line=[0, 0.5, 1, 0.5],
                events=len(self.events),
            ),
            coverage=dict(gaps=[dict(reason="disconnected")], backfills=[], uncovered_over_250ms=[]),
            files={"events.csv": dict(sha256=hashlib.sha256(data).hexdigest(), rows=len(self.events))},
            events_by_direction=dict(Counter(e[6] for e in self.events)),
        )
        if alter:
            alter(manifest)
        with ZipFile(self.package, "w") as z:
            z.writestr("manifest.json", json.dumps(manifest))
            z.writestr("events.csv", data if payload is None else payload)
            if duplicate_entry:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    z.writestr("events.csv", data)
        self.ref.write_bytes(encode(MODULE["REFERENCE"], self.refs))
        self.links.write_bytes(encode(MODULE["LINKS"], self.matches))

    def score(self, **kw):
        return MODULE["score"](self.package, self.ref, self.links, **(self.flags | kw))

    def test_three_wheeler_is_a_broad_review_only(self):
        self.refs[1][-1] = "3W"
        self.events[3][11] = "3W"
        self.write()
        self.assertIn("3W", MODULE["LABELS"])
        self.assertNotIn("3W", MODULE["DETAILED_CLASSES"])
        result = self.score()["assisted_including_human_reviews"]
        self.assertEqual(result["per_class"]["3W"]["recall"], 1)

    def test_detailed_scoring_rejects_coarse_labels_and_includes_missed_references(self):
        self.write()
        with self.assertRaisesRegex(ValueError, "itc_events.csv"):
            self.score(taxonomy="itc")
        convert = {"LV": "CAR", "HV": "BUS", "MV": "VAN"}
        for event in self.events:
            for i in (10, 11):
                event[i] = convert.get(event[i], event[i])
        self.write()
        with ZipFile(self.package) as z:
            manifest = json.loads(z.read("manifest.json"))
            data = z.read("events.csv")
        manifest["files"]["itc_events.csv"] = manifest["files"]["events.csv"]
        with ZipFile(self.package, "w") as z:
            z.writestr("manifest.json", json.dumps(manifest))
            z.writestr("itc_events.csv", data)
        with self.assertRaisesRegex(ValueError, "Invalid human class"):
            self.score(taxonomy="itc")
        for reference in self.refs:
            reference[-1] = convert.get(reference[-1], reference[-1])
        self.ref.write_bytes(encode(MODULE["REFERENCE"], self.refs))
        report = self.score(taxonomy="itc")
        self.assertIn("itc_events.csv", report["input_sha256"])
        self.assertEqual(report["taxonomy"], "itc")
        self.assertNotIn("HV", report["automatic"]["per_class"])
        self.assertEqual(report["automatic"]["per_class"]["BUS"]["recall"], 0.5)
        self.assertEqual(report["automatic"]["classification_coverage_on_known_references"], 2 / 5)
        self.assertEqual(report["automatic"]["correct_fraction_on_known_references"], 1 / 5)
        self.assertEqual(report["assisted_including_human_reviews"]["correct_fraction_on_known_references"], 3 / 5)

    def test_one_credit_per_passage_and_direction_separate_from_class(self):
        self.matches.reverse()
        self.write()
        result = self.score()
        t = result["passages"]
        self.assertEqual((t["matched"], t["missed"], t["spurious"], t["duplicates"]), (5, 1, 1, 1))
        self.assertEqual(t["precision"], 5 / 7)
        self.assertEqual(t["recall"], 5 / 6)
        self.assertEqual(t["direction_errors"], 1)
        self.assertEqual(t["direction_accuracy_on_matched"], 4 / 5)
        self.assertEqual(t["unknown_human_class"], 1)
        self.assertEqual(result["coverage"]["gaps"], 1)
        self.assertFalse(result["field_accepted"])
        self.assertEqual(
            result["input_sha256"]["links.csv"], hashlib.sha256(self.links.read_bytes()).hexdigest()
        )
        auto = result["automatic"]
        self.assertEqual(auto["known_human_matched"], 4)
        self.assertEqual(auto["unresolved_predictions"], 2)
        self.assertEqual(auto["class_accuracy_on_known_matched"], 1 / 4)
        self.assertEqual(auto["per_class"]["HV"]["precision"], 0.5)
        self.assertEqual(auto["per_class"]["HV"]["recall"], 0.5)
        self.assertEqual(auto["per_class"]["LV"]["false_positive"], 2)
        self.assertEqual(auto["per_class"]["LV"]["false_negative"], 1)
        self.assertIsNone(auto["per_class"]["MV"]["precision"])
        self.assertIsNone(auto["per_class"]["MC"]["precision"])
        self.assertEqual(auto["per_class"]["MC"]["recall"], 0)
        matrix = auto["confusion_human_rows_prediction_columns"]
        self.assertEqual(matrix["UNKNOWN"]["MV"], 1)
        self.assertEqual(matrix["MC"]["UNKNOWN"], 1)
        self.assertEqual(matrix["LV"]["MISSED"], 1)
        self.assertEqual(matrix["DUPLICATE"]["HV"], 1)
        self.assertEqual(matrix["SPURIOUS"]["LV"], 1)
        edited = result["assisted_including_human_reviews"]
        self.assertEqual(edited["events_with_manual_revision"], 2)
        self.assertEqual(edited["changed_event_labels"], 2)
        self.assertEqual(edited["per_class"]["MC"]["recall"], 1)
        self.assertEqual(edited["class_accuracy_on_known_matched"], 3 / 4)

    def test_empty_notifications_and_no_known_classes(self):
        self.events.clear()
        self.matches.clear()
        self.write()
        result = self.score()
        self.assertEqual(result["passages"]["missed"], 6)
        self.assertEqual(result["passages"]["recall"], 0)
        self.assertIsNone(result["passages"]["precision"])
        self.assertIsNone(result["automatic"]["class_accuracy_on_known_matched"])
        self.refs.clear()
        self.write()
        self.assertIsNone(self.score()["passages"]["recall"])

    def test_no_implicit_time_matching_or_partial_link_files(self):
        initial = [r[:] for r in self.matches]
        for case in (
            "missing",
            "repeated",
            "foreign",
            "double_credit",
            "no_primary",
            "foreign_ref",
            "bad_spurious",
        ):
            self.matches = [r[:] for r in initial]
            if case == "missing":
                self.matches.pop()
            elif case == "repeated":
                self.matches.append(self.matches[0])
            elif case == "foreign":
                self.matches[1][2] = "bad-session"
            elif case == "double_credit":
                self.matches[1][-1] = "primary"
            elif case == "no_primary":
                self.matches[0][-1] = "duplicate"
            elif case == "foreign_ref":
                self.matches[0][-2] = "bad-ref"
            else:
                self.matches[2][-2] = "van"
            self.write()
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.score()

    def test_scope_and_human_reference_requirements(self):
        self.write()
        for flags in [
            dict(camera="cam01"),
            dict(shift="another"),
            dict(shift="legacy"),
            dict(complete_independent_reference=False),
        ]:
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                self.score(**flags)
        for rows in (self.events, self.refs, self.matches):
            for i in (0, 1):
                old = rows[0][i]
                rows[0][i] = "wrong"
                self.write()
                with self.assertRaisesRegex(ValueError, "mismatch"):
                    self.score()
                rows[0][i] = old
        self.refs.append(self.refs[0])
        self.write()
        with self.assertRaisesRegex(ValueError, "repeated reference"):
            self.score()

    def test_manifest_hash_counts_duplicate_zip_or_event_keys(self):
        for kwargs in (
            dict(payload=encode(MODULE["EVENTS"], self.events).replace(b"HV", b"LV")),
            dict(alter=lambda m: m["files"]["events.csv"].update(rows=99)),
            dict(alter=lambda m: m["scope"].update(events=99)),
            dict(alter=lambda m: m["scope"].update(line=None)),
            dict(alter=lambda m: m.update(events_by_direction={})),
            dict(duplicate_entry=True),
        ):
            self.write(**kwargs)
            with self.assertRaises(ValueError):
                self.score()
        self.events.append(self.events[0])
        self.write()
        with self.assertRaisesRegex(ValueError, "Repeated event key"):
            self.score()

    def test_bad_revision_time_and_class_rejected(self):
        for rows, column, bad in (
            (self.events, 12, "0"),
            (self.events, 13, T),
            (self.refs, 3, "2026-08-21T09:00:00Z"),
            (self.refs, 4, "unassigned"),
            (self.refs, 5, "PENDING"),
        ):
            old = rows[3][column]
            rows[3][column] = bad
            self.write()
            with self.assertRaises(ValueError):
                self.score()
            rows[3][column] = old

    def test_cli_outputs_only_json(self):
        self.write()
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            MODULE["main"](
                [
                    "--package",
                    str(self.package),
                    "--camera",
                    CAM,
                    "--shift",
                    SHIFT,
                    "--reference",
                    str(self.ref),
                    "--links",
                    str(self.links),
                    "--complete-independent-reference",
                ]
            )
        self.assertEqual(json.loads(buffer.getvalue()), self.score())
