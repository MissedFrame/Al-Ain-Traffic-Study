"""Default promotion must not reinterpret a commissioned recording plan."""

from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from traffic_api.field_profile import inference_profile
from traffic_api.field_store import FieldConfig, FieldStore, load_config
from traffic_api.hsr_project import template


class ProfileHistoryTests(unittest.TestCase):
    def test_overhead_preflight_is_local_optional_and_recording_safe(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from traffic_api.field_service import _check_overhead

        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            _check_overhead(self.read(), self.home)
            self.assertFalse(stdout.getvalue() or stderr.getvalue())
            self.data["cameras"][0]["scene_profile"] = "overhead"
            _check_overhead(self.read(), self.home)
        self.assertIn("cam01", stdout.getvalue())
        self.assertIn("Local overhead analysis unavailable", stderr.getvalue())
        self.assertNotIn("rtsp", stdout.getvalue() + stderr.getvalue())

    def test_missing_optional_model_keeps_media_queued_and_other_cameras_available(self):
        from traffic_api.field_scheduler import Scheduler
        from unittest.mock import patch

        self.data["cameras"].append(dict(camera_id="cam02", name="S", main="rtsp://192.168.1.3/main"))
        for scene in ("overhead", "overhead_precision"):
            self.data["cameras"][0]["scene_profile"] = scene
            with self.assertLogs(level="WARNING"):
                scheduler = Scheduler(self.home, self.store, self.read())
            self.assertEqual(scheduler.overhead_blocked, {"cam01"})
            self.assertIn("VisDrone", scheduler.status("cam01")["worker_error"])
            self.assertIsNone(scheduler.status("cam02")["worker_error"])
            controls = {cid: {"enabled": True} for cid in scheduler.ids}
            scheduler.assignments = dict.fromkeys(controls, scheduler)
            with patch.object(scheduler.planner, "place"), patch.object(scheduler.planner, "rejoin"), \
                 patch.object(self.store, "next_segment", side_effect=lambda cid: {"camera": cid}) as read:
                self.assertEqual(scheduler.choose(controls), {"camera": "cam02"})
                read.assert_called_once_with("cam02")

    def test_scene_profiles_change_analysis_but_not_source_or_legacy_fingerprint(self):
        from traffic_api.field_store import camera_identity
        from traffic_api.field_profile import scene_options

        base = self.read()
        self.assertEqual(scene_options(None), {})
        self.assertIsNone(base.cameras[0].scene_profile)
        for scene in ("coverage", "dense", "dense_recovery", "hsr_precision", "parallel_precision", "dense_precision", "overhead_precision", "overhead"):
            self.data["cameras"][0]["scene_profile"] = scene
            choice = self.read()
            self.assertNotEqual(base.fingerprint, choice.fingerprint)
            self.assertEqual(camera_identity(base.cameras[0]), camera_identity(choice.cameras[0]))
            self.assertEqual(scene_options(scene), {"scene_profile": scene})
            for unsupported in [dict(batch_size=4), dict(crossing_review=True), dict(detector_backend="cuda")]:
                with self.assertRaises(ValueError):
                    self.read(**unsupported)
        for invalid in (True, "typo", "file.onnx", 42):
            self.data["cameras"][0]["scene_profile"] = invalid
            with self.assertRaises(ValueError):
                self.read()
            with self.assertRaises(ValueError):
                scene_options(invalid)

    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.home / "cameras.json"
        self.data = {"cameras": [dict(camera_id="cam01", name="N", main="rtsp://192.168.1.2/main")]}
        self.store = FieldStore(self.home)

    def read(self, **profile):
        self.path.write_text(json.dumps(self.data | profile), encoding="utf-8")
        return load_config(self.home)

    def test_new_profiles_and_standalone_explicit_overrides(self):
        for provided, expected in (
            ({}, (3, True, True)),
            (dict(requests=3), (3, True, True)),
            (dict(compact_prepare=False), (3, True, False)),
            (dict(requests=2, capacity_profile=True), (2, True, False)),
            (dict(requests=1, compact_prepare=True), (1, True, True)),
            (dict(requests=1, detector_backend="cuda"), (1, True, False)),
            (dict(capacity_profile=False), (2, False, False)),
            (dict(batch_size=4), (2, False, False)),
        ):
            with self.subTest(provided=provided):
                config = self.read(**provided)
                self.assertEqual((config.requests, config.capacity_profile, config.compact_prepare), expected)
                self.assertEqual(config.model_fields_set, {"cameras", *provided})
                self.assertEqual(inference_profile(config).get("compact_prepare", False), expected[2])
                self.assertEqual(FieldConfig.model_validate_json(config.model_dump_json()).fingerprint,
                                 config.fingerprint)
        for bad in (dict(batch_size=4, compact_prepare=True), dict(requests=3, capacity_profile=False),
                    dict(requests=1, detector_backend="cuda", capacity_profile=False)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.read(**bad)
        self.assertFalse(self.store.path.exists())

    def test_active_and_stopped_commissioned_plans_keep_exact_fingerprint(self):
        plan, _ = template(date(2027, 1, 11))
        for options, stored in (
            ({}, dict(requests=1, capacity_profile=False, compact_prepare=False)),
            ({}, dict(requests=2, capacity_profile=False, compact_prepare=False)),
            (dict(batch_size=4), dict(requests=1, batch_size=4)),
            (dict(capacity_profile=True), dict(requests=2, capacity_profile=True)),
            (dict(requests=3, capacity_profile=True), dict(requests=3, capacity_profile=True, compact_prepare=False)),
            (dict(capacity_profile=True, compact_prepare=True), dict(requests=2, capacity_profile=True, compact_prepare=True)),
            (dict(requests=1, capacity_profile=True, detector_backend="cuda"),
             dict(requests=1, capacity_profile=True, detector_backend="cuda", compact_prepare=False)),
        ):
            with self.subTest(stored=stored):
                original = FieldConfig.model_validate(self.data | stored)
                self.store.initialize(original)
                saved = self.read(**options)
                raw = self.path.read_bytes()
                self.assertEqual(saved.fingerprint, original.fingerprint)
                self.assertEqual(plan.token(saved), plan.token(original))
                self.store.initialize(saved)
                self.store.publish({})
                self.assertEqual(load_config(self.home).fingerprint, original.fingerprint)
                self.store.offline()
                self.assertEqual(load_config(self.home).fingerprint, original.fingerprint)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_explicit_profile_upgrade_requires_restart_and_never_masks_config_changes(self):
        old = self.read(requests=2)
        self.store.initialize(old)
        self.store.publish({})
        promoted = self.read(requests=3, compact_prepare=True, capacity_profile=True)
        self.assertFalse(promoted.matches_catalog(old.fingerprint))
        self.store.offline()
        self.assertFalse(promoted.matches_catalog(old.fingerprint, offline=True))
        self.assertFalse(self.read(segment_seconds=15).matches_catalog(old.fingerprint, offline=True))
        self.assertFalse(self.read(workers=[dict(worker_id="a", ssh_alias="new-host")]).matches_catalog(
            old.fingerprint, offline=True))
        self.assertEqual(self.read().fingerprint, old.fingerprint)
        self.store.initialize(promoted)
        self.assertEqual(load_config(self.home).fingerprint, promoted.fingerprint)
        self.assertEqual(self.store.analysis("cam01")["requests"], 3)
        self.assertTrue(self.store.analysis("cam01")["compact_prepare"])

    def test_pre_promotion_three_request_candidate_digest_is_stable(self):
        expected = (
            '{"cameras":[{"camera_id":"cam01","name":"N","site":null,"main":"rtsp://192.168.1.2/main",'
            '"sub":null,"line":null,"max_mbps":8.0}],"relay_port":18555,"segment_seconds":5,"reserve_gib":10,'
            '"shift_hours":24.0,"archive":null,"batch_size":1,"requests":3,"capacity_profile":true,'
            '"compact_prepare":true,"crossing_review":false,"workers":[],"local_worker":true}'
        )
        self.assertEqual(self.read().fingerprint, sha256(expected.encode()).hexdigest())
