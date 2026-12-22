"""Capacity mode must preserve owner controls and the old production profile."""
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
from threading import Event

from traffic_api.field_capacity import read_ahead
from traffic_api.field_scheduler import Scheduler
from traffic_api.field_store import FieldConfig, FieldStore


class CapacityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cfg = FieldConfig(
            cameras=[dict(camera_id=f"cam0{i}", name=f"site{i}", main=f"rtsp://192.168.1.{i}/main")
                     for i in range(1, 5)],
            workers=[dict(worker_id="remote", ssh_alias="worker")],
            capacity_profile=True, compact_prepare=True,
        )
        self.store = FieldStore(self.home)
        self.store.initialize(self.cfg)
        self.factory = Mock()
        self.owner = Scheduler(self.home, self.store, self.cfg, factory=self.factory)
        self.controls = {k: dict(enabled=True, until=time.time()+20) for k in self.owner.ids}
        self.epoch = str(uuid4())

    def add(self, seq, duration=2.5):
        d = self.home / "recordings" / "cam01" / self.epoch
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{seq}.mp4"
        f.write_bytes(b"clip")
        self.store.add(self.cfg.cameras[0], dict(
            epoch=self.epoch, sequence=seq, duration_seconds=duration, sha256="a"*64,
            path=str(f), started_at=f"2026-01-01T00:00:0{seq*3}+00:00"))
        return f

    def test_profiles_are_explicit(self):
        data = self.cfg.model_dump()
        self.assertEqual(self.owner.profile, dict(batch_size=1, requests=3, crossing_review=False, compact_prepare=True))
        for extra in [dict(capacity_profile=False),dict(batch_size=4),dict(detector_backend="cuda")]:
            with self.assertRaises(ValueError):
                FieldConfig.model_validate(data | extra)
        gpu = FieldConfig.model_validate(data | dict(detector_backend="cuda",requests=1))
        self.assertEqual(Scheduler(self.home,self.store,gpu).profile["detector_backend"],"cuda")
        cpu = FieldConfig.model_validate(data | dict(requests=3))
        self.assertEqual(Scheduler(self.home,self.store,cpu).profile["requests"],3)

    def test_poll_skips_empty_camera_lookups_then_reads_newly_sealed_work(self):
        def poll():
            snapshot = self.store.wanted(queue_hint=True)
            return {cid: dict(row, enabled=True) for cid, row in snapshot.items()}

        with patch.object(self.store, "next_segment", wraps=self.store.next_segment) as select:
            self.assertIsNone(self.owner.choose(poll()))
            select.assert_not_called()
            self.add(0)
            row = self.owner.choose(poll())
            self.assertEqual((row["camera"], row["seq"]), ("cam01", 0))
            select.assert_called_once_with("cam01")
            self.store.finish(row, error="failed")
            self.assertIsNone(self.owner.choose(poll()))
            self.assertEqual(select.call_count, 1)

    def test_deferred_queue_preserves_order_across_cameras(self):
        self.add(0)
        self.add(1)
        cfg = self.cfg.model_copy(update={"defer_analysis_during_capture": True})
        self.assertNotEqual(cfg.fingerprint, self.cfg.fingerprint)
        self.assertEqual(self.cfg.fingerprint, self.cfg.model_copy(
            update={"defer_analysis_during_capture": False}).fingerprint)
        lane = Scheduler(self.home, self.store, cfg, factory=self.factory)
        controls = {c:dict(enabled=c=="cam01", until=0) for c in lane.ids}
        controls["cam04"]["until"] = time.time() + 30
        self.assertIsNone(lane.choose(controls))
        self.assertFalse(lane._prewarm(controls))
        self.assertIn("waits", lane.status("cam01")["worker_message"])
        self.factory.assert_not_called()
        controls["cam04"]["until"] = 0
        lane.upcoming = frozenset({"cam02"})
        self.assertIsNone(lane.choose(controls))
        lane.upcoming = frozenset()
        self.assertEqual(lane.choose(controls)["seq"], 0)
        self.assertEqual(self.store.analysis("cam01")["pending"], 2)
        self.assertFalse(lane.deferred)

    def test_backlog_rebuild_and_failure(self):
        self.add(0)
        self.add(1,3.125)
        self.assertEqual(self.store.analysis("cam01")["backlog_seconds"],5.625)
        self.store.finish(self.store.next_segment("cam01"),error="bad")
        self.assertEqual(self.store.analysis("cam01")["backlog_seconds"],3.125)
        with self.store.db() as db:
            db.execute("UPDATE field_seconds SET total=100")
        self.store.initialize(self.cfg)
        self.assertEqual(self.store.analysis("cam01")["backlog_seconds"],3.125)
        self.assertEqual(self.store.analysis("cam01")["failed"],1)

    def test_fps_and_nonnegative_delay(self):
        self.add(0)
        self.store.finish(self.store.next_segment("cam01"),result=dict(
            frames=100,dispatch_ms=1250,session_frames=100,session_uvh_samples=40,session_id="test",
            counts={"LV":4},tracks=4,crossings=1,completed_at=1767225605.5,profile=self.owner.profile))
        a = self.store.analysis("cam01")
        self.assertEqual((a["processing_fps"],a["result_delay_seconds"],a["backlog_seconds"]),(80,3,0))
        self.assertIsNone(a["oldest_pending_seconds"])
        self.assertEqual(a["latest_result_profile"],self.owner.profile)
        self.assertEqual(self.store.recent_cost("cam01"),0.5)

    def test_missing_model_does_not_reserve_or_reclaim_overhead_work(self):
        local, remote = self.owner.lanes
        local.overhead_blocked.add("cam01")
        local.planner.cost.update(cam01=3, cam02=1, cam03=1, cam04=1)
        local.choose(self.controls)
        self.assertIs(local.assignments["cam01"], remote)
        local.assignments = dict.fromkeys(self.controls, remote)
        local.rejoining = True
        local.worker = Mock()
        local.planner.rejoin(local, local, self.controls)
        self.assertIs(local.assignments["cam01"], remote)
        self.assertIn(local, local.assignments.values())
        local.assignments.clear()
        remote.overhead_blocked.add("cam01")
        local.choose(self.controls)
        self.assertNotIn("cam01", local.assignments)
        self.assertIn("VisDrone", local.status("cam01")["worker_error"])

    def test_placement_respects_cost_and_keeps_existing_owners(self):
        a,b = self.owner.lanes
        a.planner.cost.update(cam01=3,cam02=1,cam03=1,cam04=1)
        a.choose(self.controls)
        self.assertEqual(a.assignments,dict(cam01=a,cam02=b,cam03=b,cam04=b))
        a.planner.observe(dict(camera="cam01",seconds=10),0.1)
        b.choose(self.controls)
        self.assertEqual(a.assignments,dict(cam01=a,cam02=b,cam03=b,cam04=b))
        del a.assignments["cam01"]
        a.cooling=True
        b.choose(self.controls)
        self.assertIs(a.assignments["cam01"], b)

    def test_prewarm_only_for_requested_live_analysis(self):
        self.owner.choose(self.controls)
        self.owner._prewarm({k:dict(enabled=False,until=v["until"]) for k,v in self.controls.items()})
        self.owner._prewarm({k:dict(enabled=True,until=0) for k in self.controls})
        self.factory.assert_not_called()
        for _ in range(2):
            self.owner._prewarm(self.controls)
        self.factory.assert_called_once()
        self.assertEqual(self.owner.status("cam01")["worker_state"],"ready")
        self.owner.release()

    def test_explicit_empty_local_analysis_reserves_once_then_expires(self):
        cfg = self.cfg.model_copy(update={"workers": []})
        lane = Scheduler(self.home, self.store, cfg, factory=self.factory)
        controls = self.store.wanted(queue_hint=True)
        head = controls["cam01"]
        head.update(enabled=True, action="analyze", request_id="manual")
        self.assertIsNone(lane.choose(controls))
        self.assertTrue(lane._prewarm(controls))
        self.assertTrue(lane.status("cam01")["worker_prepared"])
        self.assertFalse(lane.status("cam02")["worker_prepared"])
        self.assertFalse(lane.leased)
        self.assertFalse(self.store.wanted()["cam01"]["until"])
        with patch("traffic_api.field_scheduler.time.monotonic", return_value=lane.prepare_until+1):
            self.assertIsNone(lane.choose(controls))
            self.assertFalse(lane._prewarm(controls))
            lane.release()
            self.assertIsNone(lane.choose(controls))
            self.assertFalse(lane._prewarm(controls))
        self.factory.assert_called_once()
        head["request_id"] = "second"
        lane.choose(controls)
        self.assertTrue(lane._prewarm(controls))
        head.update(enabled=False, action="pause")
        lane.choose(controls)
        self.assertFalse(lane._prewarm(controls))
        self.assertFalse(lane.status("cam01")["worker_prepared"])
        lane.release()

    def test_explicit_prewarm_excludes_backlog_deferred_and_distributed(self):
        controls = self.store.wanted(queue_hint=True)
        controls["cam01"].update(enabled=True, action="analyze", request_id="intent")
        for cfg in (self.cfg, self.cfg.model_copy(update={"workers": [], "defer_analysis_during_capture": True})):
            lane = Scheduler(self.home, self.store, cfg, factory=self.factory)
            lane.choose(controls)
            self.assertFalse(lane._prewarm(controls))
        controls["cam01"]["has_queued"] = 1
        lane = Scheduler(self.home, self.store, self.cfg.model_copy(update={"workers": []}), factory=self.factory)
        lane.choose(controls)
        controls["cam01"]["has_queued"] = 0
        lane.choose(controls)
        self.assertFalse(lane._prewarm(controls))
        self.factory.assert_not_called()

    def test_queue_rate_is_weighted_by_duration_and_reset_on_release(self):
        self.owner.choose(self.controls)
        self.owner._prewarm(self.controls)
        self.owner.media_rates.extend([(5, 2), (2, 1)])
        self.assertIsNone(self.owner.status("cam01")["worker_seconds_per_video_second"])
        self.owner.media_rates.append((3, 1))
        self.assertEqual(self.owner.status("cam01")["worker_seconds_per_video_second"], .4)
        self.owner.release()
        self.assertIsNone(self.owner.status("cam01")["worker_seconds_per_video_second"])

    def test_armed_future_window_only_warms_models(self):
        self.add(0)
        self.owner.upcoming = frozenset({"cam01"})
        controls = self.store.wanted()
        self.assertTrue(self.owner._prewarm(controls))
        self.factory.assert_called_once()
        self.assertIsNone(self.owner.choose(controls))
        self.assertFalse(self.store.wanted()["cam01"]["enabled"])
        self.assertEqual(self.store.analysis("cam01")["pending"],1)
        self.owner.upcoming = frozenset()
        self.assertFalse(self.owner._prewarm(controls))
        self.owner.release()

    def test_prefetch_never_advances_or_crosses_archive(self):
        self.add(0)
        f = self.add(1)
        first = self.store.next_segment("cam01")
        with patch.object(Path,"open") as opening:
            opening.return_value.__enter__.return_value.read.return_value=b""
            read_ahead(self.store,self.home/"outside",["cam01"],first,Event())
            opening.assert_not_called()
            read_ahead(self.store,self.home/"recordings",["cam01"],first,Event())
            opening.assert_called_once_with("rb")
        self.assertEqual(self.store.next_segment("cam01")["id"],first["id"])
        self.assertEqual(self.store.analysis("cam01")["pending"],2)
        self.assertEqual(f.read_bytes(),b"clip")
