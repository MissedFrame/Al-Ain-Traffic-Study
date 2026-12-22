"""Exercise distributed dispatch with isolated catalogs, fake GPUs and in-memory SSH pipes."""

from io import BytesIO
import json
from pathlib import Path
import tempfile
from threading import Barrier, Event, Lock
import time
import unittest
from unittest.mock import Mock, patch

import test_field_checkpoint as recovery
import test_field_fleet as fixture
from traffic_api.field_scheduler import Scheduler
from traffic_api.field_store import FieldConfig
from traffic_api.field_transport import PROTOCOL, device_identity, packet, worker_admission


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.config = FieldConfig(
            cameras=[dict(camera_id="cam01", name="Site", main="rtsp://192.168.2.1/main")],
            local_worker=False,
            workers=[dict(worker_id=f"node{i}", ssh_alias=f"alias{i}") for i in range(2)],
        )
        self.owner = Scheduler(self.home, Mock(home=self.home), self.config)
        self.hello = dict(profile=self.owner.profile, protocol=PROTOCOL, pool=self.owner.pool, revision="rev")

    def test_uuid_comparison_is_scoped_and_unambiguous(self):
        uuid = b"GPU-01BCCC54-0b3c-7777-7777-123456789abc"
        with patch("traffic_api.field_transport.subprocess.run") as run:
            run.return_value.stdout = uuid + b"\r\n"
            device = device_identity("a" * 32)
            run.return_value.stdout = uuid.lower()
            self.assertEqual(device, device_identity("a" * 32))
            self.assertNotEqual(device, device_identity("b" * 32))
            for bad in [b"", b"not available", b"GPU-0", uuid + b"\n" + uuid]:
                run.return_value.stdout = bad
                with self.assertRaises(RuntimeError):
                    device_identity("a" * 32)
            with self.assertRaises(ValueError):
                device_identity(None)
            self.assertEqual(run.call_args.kwargs["timeout"], 8)

    @patch("traffic_api.field_transport.device_identity", return_value="a" * 64)
    def test_endpoint_waits_for_an_exact_grant(self, _):
        for grant in [b"", packet({"admit": "b" * 64}), packet({"ready": True})]:
            with self.assertRaisesRegex(ValueError, "not admitted"):
                worker_admission(BytesIO(grant), BytesIO(), self.hello)
        output = BytesIO()
        worker_admission(BytesIO(packet({"admit": "a" * 64})), output, self.hello)
        self.assertEqual(json.loads(output.getvalue()), dict(self.hello, gpu="a" * 64))

    def start(self, lane, gpu, *, ready=True, probe=None):
        process = Mock()
        process.stdin = BytesIO()
        greeting = self.hello if probe is None else probe
        process.stdout = BytesIO(packet(dict(greeting, gpu=gpu)) + packet(dict(self.hello, ready=ready)))
        process.poll.return_value = None
        with (
            patch("traffic_api.field_scheduler.signature", return_value="rev"),
            patch("traffic_api.field_scheduler.ProcessJob"),
            patch("traffic_api.field_scheduler.subprocess.Popen", return_value=process) as popen,
        ):
            lane.worker = lane._create(self.home, self.home, lane.stopping)
        self.addCleanup(lane.release)
        argv = popen.call_args.args[0]
        self.assertIn("-oServerAliveCountMax=3", argv)
        self.assertIn("-oStrictHostKeyChecking=yes", argv)
        self.assertEqual([json.loads(raw) for raw in process.stdin.getvalue().splitlines()],
                         [self.hello, dict(admit=gpu)])

    def test_two_aliases_cannot_claim_the_same_gpu(self):
        first, second = self.owner.lanes
        self.start(first, "a" * 64)
        with self.assertRaisesRegex(RuntimeError, "Duplicate GPU"):
            self.start(second, "a" * 64)
        self.assertEqual(self.owner.device_claims, {first: "a" * 64})
        first.release()
        self.start(second, "a" * 64)
        self.start(first, "b" * 64)
        status = self.owner.status("cam01")
        self.assertEqual(status["worker_pool_online"], 2)
        self.assertNotIn("alias", json.dumps(status))
        self.assertNotIn("a" * 64, json.dumps(status))

    def test_failed_start_releases_identity_and_bad_probe_never_claims(self):
        lane = self.owner
        for gpu, response in [
            ("0" * 63, self.hello),
            (None, self.hello),
            ("0" * 64, dict(self.hello, protocol=1)),
            ("0" * 64, dict(self.hello, profile={})),
            ("0" * 64, dict(self.hello, pool="f" * 32)),
        ]:
            with self.assertRaisesRegex(RuntimeError, "identity unavailable"):
                self.start(lane, gpu, probe=response)
            self.assertFalse(lane.device_claims)
        with self.assertRaisesRegex(RuntimeError, "model unavailable"):
            self.start(lane, "0" * 64, ready=False)
        self.assertFalse(lane.device_claims)

    def test_mixed_pool_reserves_local_gpu_while_cold(self):
        mixed = Scheduler(self.home, Mock(home=self.home), self.config.model_copy(update={"local_worker": True}))
        with patch("traffic_api.field_scheduler.device_identity", return_value="a" * 64) as identify:
            with self.assertRaisesRegex(RuntimeError, "Duplicate GPU"):
                mixed.lanes[1]._admit("a" * 64)
            mixed.lanes[2]._admit("b" * 64)
            identify.assert_called_once_with(mixed.pool)
            self.assertEqual(mixed.device_claims, {mixed.lanes[2]: "b" * 64})

    def test_missing_local_device_denies_remotes_without_repeated_probes(self):
        mixed = Scheduler(self.home, Mock(home=self.home), self.config.model_copy(update={"local_worker": True}))
        with patch("traffic_api.field_scheduler.device_identity", side_effect=FileNotFoundError) as identify:
            with self.assertRaises(FileNotFoundError):
                mixed.lanes[1]._admit("a" * 64)
            with self.assertRaisesRegex(RuntimeError, "inventory unavailable"):
                mixed.lanes[2]._admit("b" * 64)
            identify.assert_called_once_with(mixed.pool)
        self.assertFalse(mixed.device_claims)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.FleetTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store
        self.owner, self.spare = self.f.scheduler.lanes

    def test_idle_lanes_only_query_their_own_queues(self):
        self.f.enable()
        controls = self.store.wanted()
        with patch.object(self.store, "next_segment", return_value=None) as lookup:
            self.owner.choose(controls)
            self.assertEqual([c.args[0] for c in lookup.call_args_list], ["cam01", "cam03"])
            lookup.reset_mock()
            self.spare.choose(controls)
            self.assertEqual([c.args[0] for c in lookup.call_args_list], ["cam02", "cam04"])

    def test_rejoining_worker_warms_before_taking_unleased_cameras(self):
        self.f.enable()
        controls = self.store.wanted()
        for row in controls.values():
            row["until"] = time.time() + 60
        self.spare.rejoining = True
        self.spare.factory = Mock(return_value=Mock())
        self.owner.leased.add("cam01")
        self.spare.choose(controls)
        self.assertTrue(self.spare.warm_spare)
        self.assertTrue(self.spare._prewarm(controls))
        self.assertEqual(set(self.owner.assignments.values()), {self.owner})
        self.spare.choose(controls)
        self.assertIs(self.owner.assignments["cam01"], self.owner)
        self.assertEqual(self.owner.status("cam01")["worker_camera_count"], 2)
        self.assertFalse(self.spare.rejoining)
        self.assertFalse(self.spare.warm_spare)
        self.spare.release()

    def test_analysis_only_null_deadline_needs_work_before_rejoining(self):
        self.f.enable()
        with self.store.db() as db:
            db.execute("UPDATE controls SET until=NULL")
        controls = self.store.wanted()
        self.spare.rejoining = True
        self.spare.factory = Mock(return_value=Mock())
        self.assertIsNone(self.spare.choose(controls))
        self.assertFalse(self.spare._prewarm(controls))
        self.spare.factory.assert_not_called()
        self.f.add(1, 0)
        self.f.add(2, 0)
        self.assertIsNone(self.spare.choose(controls))
        self.assertTrue(self.spare._prewarm(controls))
        self.assertIsNotNone(self.spare.choose(controls))
        self.assertTrue(all(c["until"] is None for c in self.store.wanted().values()))
        self.spare.release()

    def test_return_to_original_node_restores_latest_peer_checkpoint(self):
        self.f.enable()
        controls = self.store.wanted()
        self.owner.worker = recovery._Worker(self.owner.profile)
        self.spare.worker = recovery._Worker(self.owner.profile)
        self.f.add(1, 0)
        self.owner.analyze(self.store.next_segment("cam01"))
        self.f.add(1, 1)
        self.spare.analyze(self.store.next_segment("cam01"))
        self.f.add(1, 2)
        self.f.add(2, 0)
        self.owner.assignments.update({cid: self.spare for cid in self.owner.ids})
        self.owner.planner.cost.update({cid: 1.0 for cid in self.owner.ids})
        self.owner.rejoining = True
        row = self.owner.choose(controls)
        self.assertEqual((row["camera"], row["seq"]), ("cam01", 2))
        self.owner.analyze(row)
        self.assertEqual(self.owner.worker.requests[-1]["restore_checkpoint"]["seq"], 1)
        evidence = [json.loads(record)["result"] for record in self.store.evidence("cam01")]
        self.assertEqual([r["worker_id"] for r in evidence], ["local", "spare", "local"])
        self.assertEqual([r["session_frames"] for r in evidence], [2, 4, 6])
        self.assertEqual(len({r["session_id"] for r in evidence}), 1)

    def test_rate_is_per_lane_and_resets_after_release(self):
        self.owner.worker = Mock()
        self.owner.assignments.update(cam01=self.owner, cam02=self.owner, cam03=self.spare)
        self.owner.dispatches.extend([(25, 500), (50, 2500)])
        self.spare.cooling = True
        for cid in ["cam01", "cam02"]:
            state = self.owner.status(cid)
            self.assertEqual(state["worker_processing_fps"], 25)
            self.assertEqual(state["worker_pool_unavailable"], 1)
            self.assertEqual(state["worker_pool_online"], 1)
        self.assertIsNone(self.owner.status("cam03")["worker_processing_fps"])
        self.owner.release()
        self.assertIsNone(self.owner.status("cam01")["worker_processing_fps"])

    def test_failed_worker_restarts_and_shares_a_live_shift_again(self):
        for camera in range(1, 5):
            self.f.add(camera, 0)
        self.f.enable()
        with self.store.db() as db:
            db.execute("UPDATE controls SET until=?", (time.time() + 60,))

        def replica():
            models = {cid: recovery._Worker(self.owner.profile) for cid in self.owner.ids}
            return Mock(predict=lambda request: models[request["camera_id"]].predict(request))

        broken = Mock()
        broken.predict.side_effect = BrokenPipeError()
        self.owner.factory = Mock(side_effect=[broken, replica()])
        self.spare.factory = Mock(return_value=replica())
        retry = Event()
        wait = self.owner.stopping.wait

        def wait_for_retry(seconds):
            if seconds == 10:
                return retry.wait(10)
            return wait(seconds)

        def wait_until(condition):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if condition():
                    return
                time.sleep(0.03)
            self.fail("Simulated worker pool did not reach the expected state")

        def drained():
            with self.store.db() as db:
                return db.execute("SELECT count(*) FROM segments WHERE state!='done'").fetchone()[0] == 0

        with patch.object(self.owner.stopping, "wait", side_effect=wait_for_retry), self.assertLogs(level="ERROR"):
            self.owner.thread.start()
            try:
                wait_until(drained)
                self.assertEqual(broken.predict.call_count, 1)
                self.assertEqual(self.owner.status("cam01")["worker_pool_unavailable"], 1)
                retry.set()
                wait_until(lambda: self.owner.status("cam01")["worker_camera_count"] == 2)
                self.assertEqual(self.owner.status("cam01")["worker_pool_online"], 2)
                for camera in range(1, 5):
                    self.f.add(camera, 1)
                wait_until(drained)
                for cid in self.owner.ids:
                    results = [json.loads(item)["result"] for item in self.store.evidence(cid)]
                    self.assertEqual([r["session_frames"] for r in results], [2, 4])
                    self.assertEqual(results[0]["session_id"], results[1]["session_id"])
                    self.assertEqual(results[0]["worker_id"], "spare")
                wait_until(lambda: self.owner.recovered_segments == 2)
            finally:
                retry.set()
                self.owner.close()

    def test_ten_camera_concurrent_dispatch_preserves_per_camera_order(self):
        self.f.cfg = FieldConfig(
            cameras=[dict(camera_id=f"cam{i:02d}", name=f"Site{i}", main=f"rtsp://192.168.2.{i}/main")
                     for i in range(1, 11)],
            workers=[dict(worker_id=f"node{i}", ssh_alias=f"alias{i}") for i in range(2)],
        )
        self.store.initialize(self.f.cfg)
        for camera in range(1, 11):
            for seq in range(3):
                self.f.add(camera, seq)
        self.f.enable()
        sync = Barrier(3, timeout=8)
        lock, calls = Lock(), []
        owner = Scheduler(self.f.home, self.store, self.f.cfg)

        def factory(*_):
            states = {}

            def predict(req):
                if not states:
                    sync.wait()  # All three lanes must be running in parallel.
                cid = req["camera_id"]
                with lock:
                    calls.append((cid, req["sequence"]))
                if cid not in states:
                    states[cid] = recovery._Worker(owner.profile)
                return states[cid].predict(req)

            return Mock(predict=predict)

        for lane in owner.lanes:
            lane.factory = factory
        owner.thread.start()
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                with self.store.db() as db:
                    if db.execute("SELECT count(*) FROM segments WHERE state='done'").fetchone()[0] == 30:
                        break
                time.sleep(0.05)
            self.assertEqual(owner.status("cam01")["worker_pool_online"], 3)
            self.assertEqual(len(calls), 30)
            for cid in owner.ids:
                self.assertEqual([seq for camera, seq in calls if camera == cid], [0, 1, 2])
                evidence = [json.loads(item)["result"] for item in self.store.evidence(cid)]
                self.assertEqual([r["session_frames"] for r in evidence], [2, 4, 6])
                self.assertEqual(len({r["worker_id"] for r in evidence}), 1)
        finally:
            owner.close()
        self.assertFalse(owner.leased)
        self.assertFalse(any(lane.thread.is_alive() for lane in owner.lanes))
