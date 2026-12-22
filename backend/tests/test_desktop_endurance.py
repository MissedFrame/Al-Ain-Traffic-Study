"""Observe disposable telemetry only. No network, GPU or time-consuming field tests."""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from traffic_api import desktop_endurance as e
from traffic_api.field_store import camera_identity, load_config


class Clock:
    def __init__(self):
        self.tick = 0

    def monotonic(self):
        return self.tick

    def time(self):
        return 1_800_000_000 + self.tick

    def sleep(self, delta):
        self.tick += delta


class EnduranceTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.clock = Clock()
        self.spec = dict(camera_id="cam01", name="Private camera name", max_mbps=8,
                         main="rtsp://user:SECRET@10.1.1.9:554/Main",
                         sub="rtsp://user:SECRET@10.1.1.9:554/Preview")
        self.epoch, self.shift = str(uuid4()), str(uuid4())
        self.configure()

    def configure(self):
        data = dict(cameras=[self.spec], shift_hours=25, reserve_gib=2, segment_seconds=5)
        (self.home / "cameras.json").write_text(json.dumps(data))
        self.cfg = load_config(self.home)

    def sample(self):
        elapsed = self.clock.tick
        frame = datetime.fromtimestamp(self.clock.time(), timezone.utc).isoformat()
        return dict(online=True, cameras=[dict(
            camera_id="cam01", name=self.spec["name"], state="recording", desired_running=True,
            epoch=self.epoch, shift_id=self.shift, bytes=1000 + elapsed * 100, last_frame_at=frame,
            preview=True, preview_at=frame, segments=1 + elapsed // 5, free_bytes=800 * 1024**3,
            gaps=8, callback_errors=0, restarts=0, until=1_800_100_000,
            analysis=dict(enabled=True, failed=0, pending=0, backlog_seconds=0,
                          frames=elapsed * 25, result_delay_seconds=3),
        )])

    def series(self, change, *, stop=5):
        self.clock.tick = 0
        m = e.Endurance(self.cfg, seconds=stop)
        m.observe(self.sample(), now=self.clock.time(), tick=self.clock.tick)
        self.clock.tick = stop
        sample = self.sample()
        change(sample)
        m.observe(sample, now=self.clock.time(), tick=self.clock.tick)
        return m.report()

    def test_historical_gaps_and_credential_redaction(self):
        data = self.series(lambda s: None)
        self.assertTrue(data["capture_passed"])
        self.assertTrue(data["live_analysis_passed"])
        self.assertEqual(data["cameras"]["cam01"]["gaps_added"], 0)
        self.assertFalse(data["qualified_24h_capture"])
        self.assertNotIn(self.spec["name"], json.dumps(data))
        self.assertNotIn(self.epoch, json.dumps(data))
        data = self.series(lambda s: s["cameras"][0].update(error="rtsp://user:SECRET@10.1.1.9"))
        self.assertFalse(data["capture_passed"])
        self.assertNotIn("SECRET", json.dumps(data))

    def test_age_diagnostics_distinguish_stale_preview_from_recorder_errors(self):
        old = self.sample()["cameras"][0]["preview_at"]
        report = self.series(lambda s: s["cameras"][0].update(
            preview_at=old, sampled_at=self.clock.time()-2, published_at=self.clock.time()-1,
            preview_restarts=1, preview_write_errors=2, catalog_pending_segments=2,
            catalog_delivery_failed=True, error="Catalog delivery pending",
        ))
        row = report["cameras"]["cam01"]
        self.assertEqual(row["preview_misses"], 1)
        self.assertEqual(row["health_peaks"]["preview_age_seconds"], 5)
        self.assertEqual(row["health_peaks"]["snapshot_age_seconds"], 2)
        self.assertEqual(row["health_peaks"]["publish_delay_seconds"], 1)
        self.assertEqual(row["health_peaks"]["progress_age_seconds"], 0)
        self.assertEqual(row["health_peaks"]["catalog_pending_samples"], 1)
        self.assertFalse(report["capture_passed"])

    def test_capture_interruptions(self):
        for change in (dict(gaps=9), dict(restarts=1), dict(epoch=str(uuid4())), dict(shift_id="changed"),
                       dict(callback_errors=1), dict(desired_running=False), dict(last_frame_at=None),
                       dict(last_frame_at="2023-01-01T00:00:00+00:00"), dict(free_bytes=2 * 1024**3),
                       dict(until=0), dict(state="stopped"), dict(bytes=0)):
            with self.subTest(change=change):
                self.assertFalse(self.series(lambda s: s["cameras"][0].update(change))["capture_passed"])
        self.assertFalse(self.series(lambda s: s.update(online=False))["capture_passed"])
        self.assertFalse(self.series(lambda s: s["cameras"].clear())["capture_passed"])
        self.assertFalse(self.series(lambda s: s["cameras"].extend(deepcopy(s["cameras"])))["capture_passed"])
        self.assertIn("sampling_gap", self.series(lambda s: None, stop=80)["issues"])

    def test_missing_telemetry_or_delayed_analysis_keep_capture_separate(self):
        for change in (dict(pending=4), dict(enabled=False), dict(failed=1), dict(backlog_seconds=130),
                       dict(result_delay_seconds=85), dict(frames=float("nan")), dict(frames=0)):
            with self.subTest(change=change):
                data = self.series(lambda s: s["cameras"][0]["analysis"].update(change))
                self.assertTrue(data["capture_passed"])
                self.assertFalse(data["live_analysis_passed"])
        data = self.series(lambda s: s["cameras"][0].update(preview=False))
        self.assertEqual(data["cameras"]["cam01"]["preview_misses"], 1)
        self.assertTrue(data["capture_passed"])

    def test_clock_regression_and_stalls(self):
        m = e.Endurance(self.cfg)
        for t in range(0, 41, 5):
            self.clock.tick = t
            sample = self.sample()
            sample["cameras"][0]["segments"] = 1
            m.observe(sample, now=self.clock.time() - (60 if t == 40 else 0), tick=t)
        report = m.report()
        self.assertIn("clock_change", report["issues"])
        self.assertIn("segment_stall", report["cameras"]["cam01"]["issues"])
        self.assertFalse(report["capture_passed"])

    def test_preflight_budget_and_no_new_files(self):
        with patch.object(e.shutil, "disk_usage") as disk:
            disk.return_value.free = 1
            result = e.preflight(self.home)
            self.assertEqual(result["required_bytes"], 2 * 1024**3 + 1_200_000 * e.DAY)
            self.assertIn("insufficient_archive_budget", result["issues"])
            self.assertFalse(result["preflight_passed"])
            self.assertFalse(result["cameras_contacted"])
            self.assertNotIn("SECRET", json.dumps(result))
        self.assertEqual([p.name for p in self.home.iterdir()], ["cameras.json"])

    def test_confirmed_simulation_refused_and_offline_watch_fails(self):
        with patch.object(e, "status", return_value={"online": False}):
            with self.assertRaises(ValueError):
                e.watch(self.home, seconds=5)
        self.spec["main"] = "rtsp://127.0.0.1:15555/cam01"
        self.configure()
        self.assertEqual(e.preflight(self.home)["source"], "mixed")
        with self.assertRaises(ValueError):
            e.watch(self.home, seconds=5, physical_confirmed=True)

    def test_day_gate_uses_elapsed_time_confirmation_and_archive_check(self):
        # No real endurance certification. The clock, status, capacity and archive are all fakes.
        with (patch.object(e, "time", self.clock),
              patch.object(e, "status", side_effect=lambda h: self.sample()),
              patch.object(e, "_head", return_value=1),
              patch.object(e, "preflight", return_value=dict(source="private_network", preflight_passed=True)),
              patch.object(e, "_archive_check", return_value=dict(full_hd_25=True, indexed_seconds=e.DAY)) as verify):
            for seconds, confirmed, expected in [(60, True, False), (e.DAY, False, False), (e.DAY, True, True)]:
                self.clock.tick = 0
                result = e.watch(self.home, seconds=seconds, interval=30, physical_confirmed=confirmed)
                self.assertTrue(result["duration_met"])
                self.assertEqual(result["qualified_24h_live"], expected)
                self.assertEqual(result["qualified_24h_capture"], expected)
            self.clock.tick = 0
            verify.side_effect = ValueError
            data = e.watch(self.home, seconds=e.DAY, interval=30, physical_confirmed=True)
            self.assertFalse(data["qualified_24h_capture"])
            self.assertIn("archive_check_failed", data["cameras"]["cam01"]["issues"])

    def test_interrupt_never_qualifies(self):
        with (patch.object(e, "time", self.clock), patch.object(e, "status", return_value=self.sample()),
              patch.object(e, "_head", return_value=1), patch.object(self.clock, "sleep", side_effect=KeyboardInterrupt)):
            result = e.watch(self.home, physical_confirmed=True)
            self.assertTrue(result["interrupted"])
            self.assertFalse(result["qualified_24h_capture"])

    def test_archive_epoch_probe_and_changed_media(self):
        directory = self.home / "recordings/cam01"
        folder = directory / self.epoch
        folder.mkdir(parents=True)
        db = sqlite3.connect(directory / "archive.sqlite3")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE archive_identity(id INTEGER PRIMARY KEY, camera_identity TEXT);
            CREATE TABLE epochs(id TEXT, shift_id TEXT);
            CREATE TABLE segments(epoch TEXT, sequence INTEGER, duration REAL,
                                  started TEXT, sha256 TEXT, size INTEGER, modified INTEGER);
            CREATE TABLE gaps(epoch TEXT, sequence INTEGER);
        """)
        spec = self.cfg.cameras[0]
        db.execute("INSERT INTO archive_identity VALUES(1,?)", (camera_identity(spec),))
        db.execute("INSERT INTO epochs VALUES(?,?)", (self.epoch, self.shift))
        for seq in range(2):
            path = folder / e.archive._name(seq)
            path.write_bytes(b"test")
            db.execute("INSERT INTO segments VALUES(?,?,?,?,?,?,?)",
                       (self.epoch, seq, 5, "test", sha256(b"test").hexdigest(), 4, path.stat().st_mtime_ns))
        db.commit()
        m = e.Endurance(self.cfg)
        m.observe(self.sample(), now=self.clock.time())
        camera = m.cameras["cam01"]
        probes = [({"width": 1920, "height": 1080}, 5, pts, False)
                  for pts in ([0, .000011, .04, .08], [0, .04, .08])]
        with patch.object(e.archive, "inspect_h264", side_effect=probes):
            result = e._archive_check(directory, spec, camera, 0)
            self.assertTrue(result["full_hd_25"])
        (folder / e.archive._name(0)).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            e._archive_check(directory, spec, camera, 0)
        db.execute("INSERT INTO gaps VALUES(?,?)", (self.epoch, 1))
        db.commit()
        with self.assertRaisesRegex(ValueError, "discontinuity"):
            e._archive_check(directory, spec, camera, 0)

    def test_simulation_requires_verified_evidence_and_delayed_results_stay_visible(self):
        self.spec.update(main="rtsp://127.0.0.1:15555/cam01", sub=None)
        self.configure()
        events = []
        for label, t in [("1 active", 0), ("1 sampling", 5), ("1 stopped", 10), ("analysis drained", 30)]:
            self.clock.tick = t
            rows = self.sample()["cameras"]
            rows[0]["gaps"] = 0
            events.append(dict(label=label, at=self.clock.time(), cameras=rows))
        (self.home / "observations.jsonl").write_text("\n".join(map(json.dumps, events)))
        result = dict(segments=7, frames=750, packets=750, gaps=0,
                      dimensions=[1920, 1080], delay_from_estimated_end_s={"p100": 113})
        info = dict(pilot=self.home.name, cameras={"cam01": result}, totals={"frames": 750}, media_issues=[],
                    timing=dict(wall_seconds=30, drain_seconds=20, aggregate_fps=25))
        (self.home / "verified.json").write_text(json.dumps(info))
        with self.assertRaises(FileNotFoundError):
            e.pilot(self.home)
        parity = self.home / "picture-parity.json"
        parity.write_text(json.dumps({"cam01": 750}))
        data = e.pilot(self.home)
        self.assertTrue(data["capture_passed"])
        self.assertTrue(data["analysis_complete"])
        self.assertFalse(data["live_analysis_passed"])
        self.assertFalse(data["qualified_24h_capture"])
        parity.write_text(json.dumps({"cam01": 749}))
        self.assertFalse(e.pilot(self.home)["capture_passed"])
