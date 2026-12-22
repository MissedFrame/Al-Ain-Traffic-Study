"""Blinded offline observer packets, with no model-generated reference labels."""

from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import runpy
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4


class ObserverTest(unittest.TestCase):
    def setUp(self):
        helpers = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/field-reference.py"))
        self.build = helpers["build"]
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(tmp).resolve()
        self.home = self.directory / "private"
        self.dest = self.directory / "observers"
        camera = "cam05"
        self.epoch = str(uuid4())
        folder = self.home / "recordings" / camera / self.epoch
        folder.mkdir(parents=True)
        self.clip = folder / "segment-000000000.mp4"
        self.clip.write_bytes(b"mock media")
        project = SimpleNamespace(cameras=[SimpleNamespace(camera_id=camera)],
                                  archive_root=lambda home: home / "recordings", reserve_gib=1)
        self.build.__globals__["load_config"] = lambda home: project
        self.coverage = dict(gaps=[], uncovered_over_250ms=[])
        self.offset_us = None
        self.enterContext(patch.object(helpers["review"], "_coverage", return_value=self.coverage))
        self.enterContext(patch.object(helpers["review"], "frozen", self.snapshot))

    @contextmanager
    def snapshot(self, home, camera, shift):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        try:
            db.execute("CREATE TABLE media(epoch,seq,started,duration,sha)")
            start = "2026-12-20T00:00:00.000319+00:00"
            db.execute("INSERT INTO media VALUES(?,?,?,?,?)",
                       (self.epoch, 0, start, 4, sha256(b"mock media").hexdigest()))
            end = datetime.fromisoformat(start) + timedelta(seconds=4)
            if self.offset_us is not None:
                second = end + timedelta(microseconds=self.offset_us)
                db.execute("INSERT INTO media VALUES(?,?,?,?,?)",
                           (self.epoch, 1, second.isoformat(), 4, sha256(b"mock media").hexdigest()))
                end = second + timedelta(seconds=4)
            yield db, dict(camera_id=camera, shift_id=shift, line=[0.1,0.5,0.9,0.5], start_utc=start,
                           end_utc=end.isoformat(), events=922,
                           automatic_classes={"LV": 555}, camera_name="PRIVATE")
        finally:
            db.close()

    def test_blind_verified_source_only(self):
        self.build(self.home, "cam05", "shift-1", self.dest)
        scope = json.loads((self.dest / "sources.json").read_bytes())
        self.assertEqual(set(scope), {"camera_id","shift_id","start_utc","end_utc","line","clips"})
        self.assertEqual((self.dest / scope["clips"][0]["name"]).read_bytes(), b"mock media")
        html = (self.dest / "index.html").read_text(encoding="utf-8")
        for hidden in ("automatic_classes", "PRIVATE", "__SOURCE_MANIFEST__", "__REFERENCE_UTILITIES__"):
            self.assertNotIn(hidden, html)
        self.assertFalse(list(self.dest.glob("*.csv")))
        with self.assertRaises(ValueError):
            self.build(self.home, "cam05", "shift-1", self.dest)

    def test_short_gaps_and_overlaps_refused_before_copy(self):
        self.clip.with_name("segment-000000001.mp4").write_bytes(b"mock media")
        for offset in (-250_000, -2, 2, 40_000, 250_000):
            with self.subTest(offset=offset):
                self.offset_us = offset
                with self.assertRaisesRegex(ValueError, "gap" if offset > 0 else "overlap"):
                    self.build(self.home, "cam05", "shift-1", self.dest)
                self.assertFalse(self.dest.exists())

    def test_adjacent_segments_accept_only_microsecond_rounding(self):
        self.clip.with_name("segment-000000001.mp4").write_bytes(b"mock media")
        for offset in (-1, 0, 1):
            with self.subTest(offset=offset):
                self.offset_us = offset
                manifest = self.build(self.home, "cam05", "shift-1", self.dest / str(offset))
                self.assertEqual([c["name"] for c in manifest["clips"]], ["clip-00001.mp4", "clip-00002.mp4"])

    def test_invalid_shift_and_incomplete_recording_rejected(self):
        for shift in ("legacy", "=invalid", "../outside"):
            with self.assertRaises(ValueError):
                self.build(self.home, "cam05", shift, self.dest)
        self.coverage["gaps"] = [1]
        with self.assertRaises(ValueError):
            self.build(self.home, "cam05", "shift-1", self.dest)
        self.assertFalse(self.dest.exists())

    def test_corrupt_source_cannot_be_opened_as_verified_packet(self):
        self.clip.write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            self.build(self.home, "cam05", "shift-1", self.dest)
        self.assertFalse((self.dest / "index.html").exists())

    def test_never_write_within_the_project_or_to_a_different_camera(self):
        for cid, dest in (("cam01", self.dest), ("cam05", self.home / "copy")):
            with self.assertRaises(ValueError):
                self.build(self.home, cid, "shift-1", dest)
            self.assertFalse(dest.exists())
