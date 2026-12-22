"""Field settings must stay bound to the archive and pass to trusted jobs without credentials."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from uuid import uuid4

from traffic_api.field_scheduler import Scheduler
from traffic_api.field_store import FieldConfig, FieldStore, camera_identity


def config(*, controls=None, **settings):
    camera = dict(camera_id="cam01", name="Test", main="rtsp://user:pass@192.168.2.1/main")
    return FieldConfig.model_validate(dict(cameras=[camera | settings], **(controls or {})))


def geometry():
    return dict(
        kind="turning",
        gates=[
            dict(name="North", line=[0, 0.4, 1, 0.4], enter_direction="negative_to_positive", role="entry"),
            dict(name="South", line=[0, 0.7, 1, 0.7], enter_direction="positive_to_negative", role="exit"),
        ],
        routes=[dict(origin="North", destination="South", turn="through")],
    )


class MovementConfigTests(unittest.TestCase):
    def test_legacy_fingerprint_and_identity(self):
        old = config(controls={"requests": 2})
        # Freeze the pre-capacity wire format independently of current model defaults.
        old_json = (
            '{"cameras":[{"camera_id":"cam01","name":"Test","site":null,'
            '"main":"rtsp://user:pass@192.168.2.1/main","sub":null,"line":null,"max_mbps":8.0}],'
            '"relay_port":18555,"segment_seconds":5,"reserve_gib":10,"shift_hours":24.0,'
            '"archive":null,"batch_size":1,"requests":2,"crossing_review":false,'
            '"workers":[],"local_worker":true}'
        )
        self.assertEqual(old.fingerprint, sha256(old_json.encode()).hexdigest())
        self.assertEqual(old.fingerprint, config(controls={"requests": 2}, movement=None).fingerprint)
        for current in (config(controls={"requests": 2}, movement=geometry()), config(controls={"requests": 2}, clock_offset_ms=20)):
            self.assertNotEqual(old.fingerprint, current.fingerprint)
            self.assertNotEqual(camera_identity(old.cameras[0]), camera_identity(current.cameras[0]))

    def test_pre_upgrade_default_only_matches_offline_and_implicit_requests(self):
        for opts in ({}, dict(movement=geometry())):
            implicit = config(**opts)
            explicit = config(controls={"requests": 2}, **opts)
            serial = config(controls={"requests": 1}, **opts)
            self.assertNotEqual(implicit.fingerprint, explicit.fingerprint)
            self.assertTrue(implicit.matches_catalog(explicit.fingerprint, offline=True))
            self.assertFalse(implicit.matches_catalog(explicit.fingerprint))
            self.assertNotEqual(implicit.fingerprint, serial.fingerprint)
            self.assertTrue(implicit.matches_catalog(serial.fingerprint, offline=True))
            self.assertFalse(implicit.matches_catalog(serial.fingerprint))
            self.assertFalse(explicit.matches_catalog(serial.fingerprint, offline=True))
            self.assertFalse(serial.matches_catalog(explicit.fingerprint, offline=True))
            self.assertFalse(
                implicit.matches_catalog(
                    serial.model_copy(update={"batch_size": 4}).fingerprint, offline=True
                )
            )
            self.assertEqual(camera_identity(implicit.cameras[0]), camera_identity(serial.cameras[0]))

    def test_bad_geometry_and_clock_metadata(self):
        gate = geometry()["gates"][0]
        for bad in [
            dict(kind="invalid"),
            dict(gates=[gate]),
            dict(routes=[]),
            dict(gates=[gate, dict(gate, name="B", role="exit", line=[1, 0.4, 0, 0.4])]),
            dict(routes=geometry()["routes"] * 2),
            dict(routes=[dict(origin="South", destination="North", turn="left")]),
            dict(max_travel_seconds=float("inf")),
            dict(extra=1),
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                config(movement=geometry() | bad)
        for bad in (
            dict(calibration_id="=formula"),
            dict(sync_checked_at="2026-01-01"),
            dict(sync_uncertainty_ms=-1),
            dict(clock_offset_ms=True),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                config(**bad)

    def test_scheduler_sends_calibration_and_dashboard_counts(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        settings = dict(
            clock_offset_ms=-120,
            sync_uncertainty_ms=11,
            sync_checked_at="2026-01-01T00:00:00Z",
            calibration_id="v01",
        )
        current = config(movement=geometry(), **settings)
        store = FieldStore(home)
        store.initialize(current)
        path = home / "recordings" / "cam01" / "test.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"clip")
        store.add(
            current.cameras[0],
            dict(
                epoch=str(uuid4()),
                sequence=0,
                duration_seconds=2,
                started_at="2026-01-01T00:00:00Z",
                path=str(path),
                sha256=sha256(b"clip").hexdigest(),
            ),
        )
        with self.assertRaisesRegex(ValueError, "separate field home"):
            store.initialize(config())
        scheduler = Scheduler(home, store, current)
        scheduler.worker = Mock()
        job = store.next_segment("cam01")
        reply = dict(
            camera_id="cam01",
            epoch=job["epoch"],
            sequence=0,
            session_id=str(uuid4()),
            frames=2,
            session_frames=2,
            uvh_samples=1,
            tracks=1,
            counts=dict(LV=1),
            events=[],
            tracks_detail=[],
            crossings=None,
            movements=[],
            movement_counts=dict(LV=1),
            gate_events=[],
            movement_quality=dict(pending_entries=0),
            **settings,
        )
        scheduler.worker.predict.return_value = reply
        with self.assertRaisesRegex(RuntimeError, "Invalid analysis"):
            scheduler.analyze(job)
        scheduler.worker.predict.return_value = dict(
            reply, movement_config=geometry(), profile=scheduler.profile,
            checkpoint=dict(
                version=1, camera="cam01", epoch=job["epoch"], seq=0, session=reply["session_id"],
                frame_id=2, counts=reply["counts"], motion=[],
            ),
        )
        scheduler.analyze(job)
        request = scheduler.worker.predict.call_args.args[0]
        self.assertNotIn("rtsp", str(request))
        self.assertEqual(request["movement"], geometry())
        self.assertEqual({k: request[k] for k in settings}, settings)
        analysis = store.analysis("cam01")
        self.assertEqual(analysis["latest_result_profile"], scheduler.profile)
        self.assertEqual((analysis["movement_kind"], analysis["movements"]), ("turning", 1))
        self.assertEqual(analysis["movement_quality"], dict(pending_entries=0))
