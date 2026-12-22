"""Exercise fleet dispatch without camera, network, CUDA or installed application state."""

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4, uuid5, NAMESPACE_URL

from traffic_api.field_store import FieldStore, FieldConfig, Command, camera_identity
from traffic_api.field_scheduler import Scheduler
from traffic_api.field_transport import header, packet, send_segment, serve_jobs


class FleetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.cfg = FieldConfig.model_validate(
            dict(
                workers=[dict(worker_id="spare", ssh_alias="test-spare")],
                cameras=[
                    dict(camera_id=f"cam0{i}", name=f"test{i}", main=f"rtsp://192.168.1.{i}/main")
                    for i in range(1, 5)
                ],
            )
        )
        self.store = FieldStore(self.home)
        self.store.initialize(self.cfg)
        self.store.publish({})
        self.epoch = str(uuid4())
        self.scheduler = Scheduler(self.home, self.store, self.cfg)

    def add(self, n=1, seq=0, **kwargs):
        spec = self.cfg.cameras[n - 1]
        epoch = kwargs.pop("epoch", self.epoch)
        path = self.home / "recordings" / spec.camera_id / epoch / f"{seq}.mp4"
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"clip")
        row = dict(
            epoch=epoch,
            sequence=seq,
            duration_seconds=2,
            sha256=sha256(b"clip").hexdigest(),
            path=str(path),
            started_at=f"2026-01-01T00:00:{seq * 2:02d}+00:00",
        )
        row.update(kwargs)
        self.store.add(spec, row)
        return row

    def enable(self):
        self.store.publish({})
        return self.store.control(self.cfg, Command(camera_id="all", action="analyze"))

    def test_pinned_lanes_exclude_busy_camera(self):
        for number in range(1, 5):
            self.add(number)
        self.enable()
        controls = self.store.wanted()
        a, b = self.scheduler.lanes
        for lane, camera in ((a, "cam01"), (b, "cam02"), (a, "cam03"), (b, "cam04")):
            self.assertEqual(lane.choose(controls)["camera"], camera)
            a.leased.add(camera)
        self.assertIsNone(a.choose(controls))
        self.assertIsNone(b.choose(controls))
        a.leased.clear()
        a.tripped = True
        a.assignments.clear()
        self.assertIsNone(a.choose(controls))
        self.assertEqual(b.choose(controls)["camera"], "cam01")

    def test_retry_storm_bounded_and_user_reenable(self):
        self.add()
        self.enable()
        scheduler = Scheduler(self.home, self.store, self.cfg.model_copy(update={"workers": []}))

        def create(*_):
            worker = Mock()
            worker.predict.return_value = {"error": "CUDA offline", "retryable": True}
            return worker

        scheduler.factory = Mock(side_effect=create)
        seen = []

        def wait(seconds):
            if len(seen) > 8:
                scheduler.stopping.set()
                raise AssertionError("Unbounded retries")
            seen.append(seconds)
            if seconds == 1:
                self.assertTrue(scheduler.tripped)
                self.enable()
            if len(seen) == 5:
                scheduler.stopping.set()

        with patch.object(scheduler.stopping, "wait", side_effect=wait), self.assertLogs(level="ERROR"):
            scheduler.run()
        self.assertEqual(scheduler.factory.call_count, 4)
        self.assertEqual(self.store.analysis("cam01")["pending"], 1)
        self.assertEqual(self.store.analysis("cam01")["failed"], 0)

    @staticmethod
    def result(req):
        result = dict(
            camera_id=req["camera_id"],
            epoch=req["epoch"],
            sequence=req["sequence"],
            session_id=str(uuid4()),
            frames=2,
            session_frames=2,
            uvh_samples=1,
            tracks=0,
            counts={},
            events=[],
            tracks_detail=[],
            crossings=None,
        )
        if req.get("checkpoint_enabled"):
            result["checkpoint"] = dict(
                version=1, camera=req["camera_id"], epoch=req["epoch"], seq=req["sequence"],
                session=result["session_id"], frame_id=result["session_frames"], counts={}, motion=[],
            )
        return result

    def test_failover_without_double_commit(self):
        self.add()
        self.enable()
        scheduler = self.scheduler
        broken = Mock()
        broken.predict.side_effect = BrokenPipeError()
        scheduler.factory = Mock(return_value=broken)
        spare = Mock()
        spare.predict.side_effect = self.result
        scheduler.lanes[1].factory = Mock(return_value=spare)
        with self.assertLogs(level="ERROR"):
            scheduler.thread.start()
            try:
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline and self.store.analysis("cam01")["pending"]:
                    time.sleep(0.05)
                self.assertEqual(self.store.analysis("cam01")["pending"], 0)
            finally:
                scheduler.close()
        self.assertEqual(broken.predict.call_count, 1)
        self.assertEqual(spare.predict.call_count, 1)
        self.assertEqual(json.loads(next(self.store.evidence("cam01")))["result"]["worker_id"], "spare")

    def test_busy_write_retries_without_repeating_inference(self):
        self.add()
        self.enable()
        self.store.busy_timeout = 0.01
        scheduler = self.scheduler
        scheduler.worker = Mock()
        scheduler.worker.predict.side_effect = self.result
        with self.store.db() as writer:
            writer.execute("BEGIN IMMEDIATE")

            def unlock(_):
                writer.rollback()
                return False

            with patch.object(scheduler.stopping, "wait", side_effect=unlock) as wait:
                scheduler.analyze(self.store.next_segment("cam01"))
            wait.assert_called_once_with(0.25)
        self.assertEqual(scheduler.worker.predict.call_count, 1)
        self.assertEqual(self.store.analysis("cam01")["pending"], 0)

    def test_original_clock_metadata_and_bad_pts(self):
        self.add(seq=2, archive_id=3)
        self.add(seq=0, archive_id=1)
        self.add(seq=1, archive_id=2, discontinuity=True, source_pts_discontinuity=True)
        self.assertEqual(self.store.archive_cursor("cam01"), 3)
        worker = self.scheduler.worker = Mock()
        worker.predict.side_effect = lambda req: (
            {"error": "bad", "retryable": False} if req["source_pts_discontinuity"] else self.result(req)
        )
        for i in range(3):
            row = self.store.next_segment("cam01")
            self.assertEqual(row["seq"], i)
            self.scheduler.analyze(row)
            req = worker.predict.call_args.args[0]
            self.assertEqual(req["started_at"], row["started"])
            self.assertEqual(req["discontinuity"], i == 1)
        self.assertEqual(self.store.analysis("cam01")["failed"], 1)
        self.assertEqual(self.store.analysis("cam01")["pending"], 0)
        self.enable()
        self.assertEqual(self.store.next_segment("cam01")["seq"], 1)

    def test_recovery_does_not_mask_latest_live_and_rebuilds_depth(self):
        self.add(seq=2)
        self.add(epoch=str(uuid5(NAMESPACE_URL, "recovered")))
        self.assertEqual(self.store.analysis("cam01")["recovery_pending"], 1)
        with self.store.db() as db:
            db.execute("UPDATE field_depth SET pending=10")
        self.store.initialize(self.cfg)
        self.assertEqual(self.store.analysis("cam01")["pending"], 2)
        self.scheduler.worker = Mock()
        self.scheduler.worker.predict.side_effect = self.result
        self.scheduler.analyze(self.store.next_segment("cam01"))
        sid = self.store.analysis("cam01")["session_id"]
        self.scheduler.analyze(self.store.next_segment("cam01"))
        out = self.store.analysis("cam01")
        self.assertEqual(sid, out["session_id"])
        self.assertGreater(out["latest_live_at"], out["latest_recovery_at"])
        self.assertEqual(out["recovery_pending"], 0)

    def test_authenticated_transport_payload_and_checksum(self):
        item = self.add()
        request = dict(path=item["path"], sha256=item["sha256"], camera_id="cam01")
        wire = BytesIO()
        send_segment(wire, request, "job")
        self.assertNotIn(b"path", wire.getvalue())
        engine = Mock()
        engine.process.return_value = {"frames": 1}
        response = BytesIO()
        serve_jobs(engine, BytesIO(wire.getvalue()), response)
        self.assertEqual(json.loads(response.getvalue())["id"], "job")
        self.assertFalse(Path(engine.process.call_args.args[0]["path"]).exists())
        for bad in (
            wire.getvalue()[:-1],
            wire.getvalue()[:-1] + b"X",
            packet(dict(id="A", size=1, request=request)),
        ):
            with self.assertRaises((ValueError, EOFError)):
                serve_jobs(engine, BytesIO(bad), BytesIO())
        self.assertEqual(engine.process.call_count, 1)
        with self.assertRaises(ValueError):
            header(BytesIO(b"x" * 20000))

    def test_default_profile_and_config(self):
        cfg = FieldConfig(cameras=self.cfg.cameras)
        self.assertEqual(
            (cfg.batch_size, cfg.requests, cfg.crossing_review, cfg.local_worker, cfg.workers),
            (1, 3, False, True, []),
        )
        self.assertTrue(cfg.compact_prepare and cfg.capacity_profile)
        self.assertEqual(self.scheduler.profile, dict(batch_size=1, requests=3, crossing_review=False, compact_prepare=True))
        for lane in self.scheduler.lanes:
            self.assertEqual(lane.profile, self.scheduler.profile)
        for requests, batch in ((1, 1), (2, 1), (1, 4), (2, 4)):
            custom = FieldConfig(cameras=cfg.cameras, requests=requests, batch_size=batch)
            self.assertFalse(custom.compact_prepare or custom.capacity_profile)
            profile = Scheduler(self.home, self.store, custom).profile
            self.assertEqual(profile, dict(requests=requests, batch_size=batch, crossing_review=False))
        for fields in (
            dict(requests=3, capacity_profile=False),
            dict(requests=4),
            dict(batch_size=8),
            dict(local_worker=False),
            dict(workers=[dict(worker_id="local", ssh_alias="remote")]),
            dict(workers=[dict(worker_id="w", ssh_alias="-option")]),
        ):
            with self.assertRaises(ValueError):
                FieldConfig(cameras=cfg.cameras, **fields)
        spec = self.cfg.cameras[0]
        self.assertEqual(
            camera_identity(spec),
            camera_identity(
                spec.model_copy(update={"main": spec.main.replace("rtsp://", "rtsp://user:test@")})
            ),
        )
        self.assertNotEqual(camera_identity(spec), camera_identity(spec.model_copy(update={"site": "other"})))
