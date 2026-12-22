"""Transactional checkpoint and worker failure tests with no GPU or live services."""

from io import BytesIO
from pathlib import Path
import json
import sqlite3
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import test_field_fleet as fixture
from traffic_api import field_checkpoint as checkpoint
from traffic_api.field_scheduler import Scheduler
from traffic_api.field_transport import send_segment, serve_jobs


class _Worker:
    """A lost process cannot continue without an explicit snapshot."""

    def __init__(self, profile):
        self.profile = profile
        self.state = None
        self.requests = []

    def predict(self, request):
        self.requests.append(request)
        assert request["checkpoint_enabled"] is True
        if "restore_checkpoint" in request:
            self.state = request["restore_checkpoint"]
        if request["discontinuity"]:
            self.state = None
        out = fixture.FleetTests.result(request)
        if self.state:
            out.update(
                session_id=self.state["session"], session_frames=self.state["frame_id"] + out["frames"]
            )
        self.state = dict(
            version=checkpoint.VERSION, camera=out["camera_id"], epoch=out["epoch"], seq=out["sequence"],
            session=out["session_id"], frame_id=out["session_frames"], counts=out["counts"], motion=[],
        )
        out.update(profile=self.profile, checkpoint=self.state)
        return out


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.FleetTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store
        self.config = self.f.cfg.model_copy(update={"capacity_profile": True})
        self.owner = self.scheduler()
        self.spare = self.owner.lanes[1]
        self.spare.worker = _Worker(self.spare.profile)

    def scheduler(self):
        scheduler = Scheduler(self.f.home, self.store, self.config)
        scheduler.worker = _Worker(scheduler.profile)
        return scheduler

    def add(self, seq, **kwargs):
        self.f.add(seq=seq, archive_id=seq+1, **kwargs)
        return self.store.next_segment("cam01")

    def last(self):
        return json.loads(self.store.previous("cam01", 1000)["result"])

    def test_reassignment_restart_and_warm_resident_tip(self):
        self.owner.analyze(self.add(0))
        head = self.last()
        self.assertNotIn("checkpoint", head)
        self.owner.analyze(self.add(1))
        self.assertNotIn("restore_checkpoint", self.owner.worker.requests[-1])
        self.spare.analyze(self.add(2))
        self.assertTrue(self.last()["recovery"]["resumed"])
        self.assertEqual(self.last()["worker_id"], "spare")
        self.assertEqual(self.spare.recovered_segments, 1)
        self.assertEqual(self.last()["session_id"], head["session_id"])
        self.assertEqual(self.last()["session_frames"], 6)
        self.spare.worker = _Worker(self.spare.profile)
        self.spare.analyze(self.add(3))
        self.assertEqual(self.spare.recovered_segments, 2)
        self.assertEqual(self.last()["session_uvh_samples"], 4)
        self.store.initialize(self.config)
        self.scheduler().analyze(self.add(4))
        self.assertEqual(self.last()["session_id"], head["session_id"])
        self.assertEqual(self.last()["session_frames"], 10)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM field_checkpoints").fetchone()[0], 1)

    def test_atomic_failure_then_fresh_lane_recovers_without_duplicate(self):
        self.owner.analyze(self.add(0))
        row = self.add(1)
        head = self.last()
        with self.store.db() as db:
            db.execute("""CREATE TRIGGER fail_save BEFORE UPDATE ON field_checkpoints
                          BEGIN SELECT RAISE(ABORT,'simulated power loss'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.owner.analyze(row)
        self.assertEqual(self.last(), head)
        self.assertEqual(self.store.next_segment("cam01")["id"], row["id"])
        with self.store.db() as db:
            db.execute("DROP TRIGGER fail_save")
        self.spare.analyze(row)
        self.assertEqual(self.last()["session_id"], head["session_id"])
        self.assertEqual(self.last()["session_frames"], 4)
        self.assertEqual(self.last()["session_uvh_samples"], 2)
        self.assertIsNone(self.store.next_segment("cam01"))
        with self.assertRaisesRegex(RuntimeError, "Stale"):
            self.scheduler().analyze(row)
        self.assertEqual(self.last()["worker_id"], "spare")

    def test_corruption_blocks_before_delivering_to_worker(self):
        self.owner.analyze(self.add(0))
        with self.store.db() as db:
            db.execute("UPDATE field_checkpoints SET payload='{}'")
        row = self.add(1)
        with self.assertRaisesRegex(RuntimeError, "damaged"):
            self.spare.analyze(row)
        self.assertFalse(self.spare.worker.requests)
        self.assertIsNotNone(self.store.next_segment("cam01"))

    def test_no_restore_across_shift_boundary(self):
        self.owner.analyze(self.add(0))
        original = self.last()["session_id"]
        self.spare.analyze(self.add(1, shift_id=str(uuid4())))
        self.assertNotIn("restore_checkpoint", self.spare.worker.requests[-1])
        self.assertNotEqual(self.last()["session_id"], original)
        self.assertFalse(self.last()["recovery"]["resumed"])

    def test_cannot_swap_session_on_restore(self):
        self.owner.analyze(self.add(0))
        row = self.add(1)
        bad = self.spare.worker = Mock()
        bad.predict.side_effect = fixture.FleetTests.result
        with self.assertRaisesRegex(RuntimeError, "resume"):
            self.spare.analyze(row)
        self.assertEqual(self.store.next_segment("cam01")["id"], row["id"])

    def test_rejected_snapshot_does_not_quarantine_good_media(self):
        self.owner.analyze(self.add(0))
        row = self.add(1)
        self.spare.worker = Mock()
        self.spare.worker.predict.return_value = {"error": "incompatible software", "retryable": False}
        with self.assertRaisesRegex(RuntimeError, "recovery rejected"):
            self.spare.analyze(row)
        self.assertEqual(self.store.next_segment("cam01")["id"], row["id"])
        self.assertEqual(self.store.analysis("cam01")["failed"], 0)

    def test_offline_restore_rebinds_paths_and_resumes_pending_successor(self):
        import test_field_backup as backups

        f = backups.FieldBackupTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        cfg = f.config.model_copy(update={"capacity_profile": True})
        (f.home / "cameras.json").write_text(cfg.model_dump_json())
        store = f.service.store
        store.initialize(cfg)
        with backups.Archive(
            f.directory, "ffprobe", lambda _: None, identity=backups.camera_identity(cfg.cameras[0])
        ) as archive:
            folder = archive.begin(str(uuid4()))
            with patch("traffic_api.field_media_archive._probe", return_value=(2.0, False, 0.0)):
                for seq in (0, 1):
                    (folder / f"segment-{seq:09d}.mp4.part").write_bytes(b"private fixture")
                    archive._accept(seq, seq * 2, False)
            archive.finish("stopped")
        f.service.reconcile()
        for _ in range(2):
            lane = Scheduler(f.home, store, cfg)
            lane.worker = _Worker(lane.profile)
            lane.analyze(store.next_segment("cam01"))
        pending = store.next_segment("cam01")
        before = json.loads(store.previous("cam01", pending["archive_id"])["result"])
        backup = backups.backup
        receipt = backup.create(f.home, f.snapshot)
        self.assertEqual(backup.restore(f.snapshot, f.restored), receipt)
        restored = backups.load_config(f.restored)
        service = backups.FieldService(f.restored, restored)
        service.store.initialize(restored)
        service.reconcile()
        lane = Scheduler(f.restored, service.store, restored)
        lane.worker = _Worker(lane.profile)
        row = service.store.next_segment("cam01")
        self.assertNotEqual(row["path"], pending["path"])
        self.assertTrue(Path(row["path"]).is_relative_to(f.restored))
        lane.analyze(row)
        after = json.loads(service.store.previous("cam01", 999)["result"])
        self.assertEqual(after["session_id"], before["session_id"])
        self.assertEqual(after["session_frames"], 4)
        self.assertTrue(after["recovery"]["resumed"])
        self.assertEqual(backup.verify(f.snapshot), receipt)
        self.assertEqual(store.next_segment("cam01"), pending)

    def test_snapshot_must_describe_current_result(self):
        row = self.add(0)
        worker = self.owner.worker
        def inconsistent(request):
            result = worker.predict(request)
            result["checkpoint"]["seq"] += 1
            return result
        self.owner.worker = Mock()
        self.owner.worker.predict.side_effect = inconsistent
        with self.assertRaisesRegex(ValueError, "completed segment"):
            self.owner.analyze(row)
        self.assertEqual(self.store.next_segment("cam01")["id"], row["id"])

    def test_transport_accepts_checkpoint_above_old_header_limit(self):
        row = self.add(0)
        body = BytesIO()
        save = {"opaque": "x" * 200_000}
        send_segment(body, dict(path=row["path"], sha256=row["sha"], restore_checkpoint=save), "tx")
        body.seek(0)
        engine = Mock()
        engine.process.return_value = {}
        serve_jobs(engine, body, BytesIO())
        request = engine.process.call_args.args[0]
        self.assertEqual(request["restore_checkpoint"], save)
        self.assertFalse(Path(request["path"]).exists())

    def test_limits_and_nonfinite_fields(self):
        with self.assertRaises(ValueError):
            checkpoint.encode(dict(changed=float("nan")))
        with self.assertRaisesRegex(ValueError, "size"):
            checkpoint.encode(dict(data="x" * checkpoint.MAX_BYTES))

    def test_invalid_continuity(self):
        previous = self.add(0)
        self.owner.analyze(previous)
        row = self.add(1)
        self.assertTrue(checkpoint.contiguous(previous, row))
        for key, value in (("camera", "cam02"), ("epoch", "other"), ("shift_id", "other"),
                           ("started", None), ("started", "2026-01-01T00:00:02.003+00:00"),
                           ("seq", 4), ("source_pts_discontinuity", 1), ("discontinuity", 1)):
            self.assertFalse(checkpoint.contiguous(previous, dict(row, **{key: value})), key)
