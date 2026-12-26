"""Local, deterministic checks of the optional TMC detector comparison."""

import csv
import gzip
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest

from traffic_api.tmc_source import NotReady

module = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tmc-rescan.py"))


def event(track, entry, route="R1", session="A", kind="movement", decision="pending"):
    return dict(
        id=str(track),
        session_id=session,
        track_id=track,
        route_id=route,
        entry_us=entry,
        exit_us=entry + 1000000,
        kind=kind,
        decision=decision,
    )


def draft(*events):
    return dict(job_id="job", revision=0, context={"source_id": "input"}, plan={}, events=list(events))


class Comparison(unittest.TestCase):
    def test_two_clocks_route_session_and_effective_decisions(self):
        saved = draft(
            event(1, 0),
            event(2, 2000000),
            event(3, 4000000),
            event(4, 6000000, session="B"),
            event(5, 8000000, decision="reject"),
            event(6, 10000000, kind="exception"),
            event(7, 12000000, kind="exception", decision="accept"),
        )
        second = draft(
            event(99, 250000),
            event(1, 2100000, route="R2"),
            event(3, 4000000) | dict(exit_us=5250001),
            event(4, 6000000),
            event(7, 12000000),
            event(9, 14000000, kind="exception"),
        )
        metrics, rows = module["compare"](saved, second)
        self.assertEqual(
            [
                metrics[key]
                for key in ("saved", "second", "matched", "different_route", "saved_only", "second_only")
            ],
            [5, 5, 2, 1, 2, 2],
        )
        self.assertEqual(rows[-2]["second_track_id"], 99)
        self.assertEqual(rows[-2]["saved_track_id"], 1)
        self.assertTrue(metrics["diagnostic_only"])
        self.assertEqual(module["compare"](draft(), draft())[1], [])
        with self.assertRaises(NotReady):
            module["compare"](saved, dict(second, plan={"different": True}))

    def test_one_to_one_and_no_overwrite(self):
        old = draft(event(1, 0))
        second = draft(event(2, 100), event(3, 200))
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "report")
            result = module["write"](target, old, second)
            self.assertEqual(result["matched"], 1)
            self.assertEqual(result["ambiguous_matches"], 1)
            with (target / "comparison.csv").open(encoding="utf-8-sig") as stream:
                self.assertEqual(
                    [row["status"] for row in csv.DictReader(stream)], ["second_only", "same_route_and_times"]
                )
            with self.assertRaises(FileExistsError):
                module["write"](target, old, second)

    def test_preview_encodes_labels_and_does_not_copy_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "original clip.mp4")
            path.write_bytes(b"example")
            doc = draft()
            doc["plan"] = {"label": "</script><i>text</i>"}
            trace = [dict(clips=[dict(path=str(path), sha="video")])]
            target = Path(tmp, "review")
            module["write"](target, doc, doc, trace)
            html = (target / "review.html").read_text(encoding="utf-8")
            self.assertNotIn("<i>text</i>", html)
            self.assertNotIn("/*DATA*/null", html)
            self.assertIn("media-src file:", html)
            self.assertFalse(list(target.glob("*.mp4")))

    def test_frame_integrity_and_zero_detection_frames(self):
        clip = dict(session_id="A", offset_frames=0, frames=2, start_us=0, epoch=1, seq=0, sha="digest")

        def part(clip):
            return [10000, 50000], iter([(1, 0, []), (2, 40000, [])])

        source = SimpleNamespace(
            source_id="src",
            clips=[clip],
            by_session={"A": [clip]},
            part=part,
            context=lambda key, plan: dict(job_id=key),
        )
        gate = dict(name="a", line=[0.1, 0.2, 0.9, 0.2], enter_direction="negative_to_positive")
        plan = dict(
            kind="turning",
            gates=[gate, dict(gate, name="b", line=[0.1, 0.8, 0.9, 0.8])],
            routes=[dict(origin="a", destination="b", turn="Through")],
        )
        doc = dict(plan=plan, sensitivity=False, context=dict(source_id="src", clips=[clip]))
        header = dict(profile=module["PROFILE"], model=module["MODEL"])
        first = ["A", 1, 0, []]
        second = ["A", 2, 40000, [[3, "car", True, [0.2, 0.2, 0.4, 0.4]]]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "trace.gz")

            def replay(*rows):
                with gzip.open(path, "wt") as log:
                    for row in rows:
                        print(json.dumps(row), file=log)
                return module["alternative"](source, doc, path)

            self.assertEqual(replay(header, first, second)["quality"]["observations"], 1)
            for rows in (
                [{}, first, second],
                [header, second],
                [header, first],
                [header, first, second, second],
                [header, first, ["B", 2, 40000, []]],
                [header, first, ["A", 2, 41000, []]],
            ):
                with self.subTest(rows=rows), self.assertRaises(NotReady):
                    replay(*rows)
