"""Validate the field pilot CLI without opening a socket, camera, or model."""

from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from runpy import run_path
import json
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from traffic_api.field_store import FieldConfig
from traffic_api.field_profile import inference_profile


class PilotProfileTests(unittest.TestCase):
    def test_legacy_media_issues_and_quarantined_only_camera_are_reported(self):
        script = Path(__file__).resolve().parents[2] / "scripts/field-verify.py"
        verify = run_path(str(script))["verify"]
        config = FieldConfig(cameras=[
            dict(camera_id="cam01", name="A", main="rtsp://127.0.0.1:19555/a"),
            dict(camera_id="cam02", name="B", main="rtsp://127.0.0.1:19555/b", scene_profile="dense"),
        ])
        row = dict(epoch="epoch", sequence=1, sha256="abc")
        evidence = json.dumps(dict(camera="cam01", seq=1, epoch="epoch", sha="abc", state="queued",
                                   seconds=5, started="2026-01-01T00:00:00Z", result=None))
        store = Mock()
        store.evidence.side_effect = [[evidence], []]
        # A one-frame gap at 25 FPS can pass the old duration rounding check.
        with TemporaryDirectory() as tmp, patch.dict(
            verify.__globals__,
            load_config=Mock(return_value=config),
            FieldStore=Mock(return_value=store),
            checked_media=Mock(side_effect=[[(row, ((1920, 1080), 124, True, 1))], []]),
            iter_gaps=Mock(side_effect=[[], [dict(reason="h264_decode_error")]]),
        ):
            result = verify(Path(tmp))
        self.assertEqual(result["totals"]["decode_errors"], 1)
        self.assertEqual(result["totals"]["clock_anomalies"], 1)
        self.assertEqual(result["media_issues"], [
            dict(camera="cam01", epoch="epoch", sequence=1, decode_error=True, clock_anomaly=True,
                 long_intervals=1)
        ])
        self.assertNotIn("scene_profile", result["cameras"]["cam01"]["profile"])
        quarantined = result["cameras"]["cam02"]
        self.assertEqual(quarantined["profile"]["scene_profile"], "dense")
        self.assertIsNone(quarantined["dimensions"])
        self.assertEqual(quarantined["gap_reasons"], {"h264_decode_error": 1})

    def test_simulated_network_queue_matches_camera_relay(self):
        script = Path(__file__).resolve().parents[2] / "scripts/field-pilot.py"
        sources = run_path(str(script))["Sources"]
        with TemporaryDirectory() as tmp, patch.dict(sources.__init__.__globals__, fixture=Mock()):
            sources(Path(tmp), 10, 1920, 0.1)
            server = json.loads((Path(tmp) / "sources.yml").read_bytes())
        self.assertEqual(server["writeQueueSize"], 2048)
        self.assertEqual(len(server["paths"]), 20)

    def test_pilot_delay_distribution_includes_the_tail(self):
        script = Path(__file__).resolve().parents[2] / "scripts/field-verify.py"
        percentiles = run_path(str(script))["percentiles"]
        self.assertEqual(percentiles([]), {})
        self.assertEqual(percentiles([4.2]), dict(p50=4.2, p95=4.2, p99=4.2, p100=4.2))
        self.assertEqual(percentiles(range(100, 0, -1)), dict(p50=50, p95=95, p99=99, p100=100))

    @classmethod
    def setUpClass(cls):
        script = Path(__file__).resolve().parents[2] / "scripts/field-pilot.py"
        cls.parse_args = staticmethod(run_path(str(script))["parse_args"])

    def test_hsr_and_regular_use_the_production_field_settings(self):
        for flags in ([], ["--analysis"], ["--hsr", "--analysis", "--levels", "2"]):
            args = self.parse_args(flags)
            self.assertEqual((args.requests, args.batch_size, args.crossing_review), (3, 1, False))
            self.assertTrue(args.capacity_profile and args.compact_prepare)
            self.assertEqual(args.detector_backend, "openvino")
            for key in ("requests", "batch_size", "crossing_review", "capacity_profile", "compact_prepare", "detector_backend"):
                self.assertEqual(getattr(args, key), FieldConfig.model_fields[key].default)

    def test_previous_production_and_comparison_profiles(self):
        for flags in (["--requests", "2"], ["--no-capacity-profile"]):
            old = self.parse_args(flags)
            self.assertEqual((old.requests, old.capacity_profile, old.compact_prepare), (2, False, False))
        simple = self.parse_args(["--requests", "3", "--no-compact-prepare"])
        self.assertTrue(simple.capacity_profile)
        self.assertFalse(simple.compact_prepare)
        paired = self.parse_args(["--requests", "2", "--capacity-profile", "--compact-prepare"])
        self.assertEqual((paired.requests, paired.capacity_profile, paired.compact_prepare), (2, True, True))
        cuda = self.parse_args(["--requests", "1", "--detector-backend", "cuda", "--compact-prepare"])
        self.assertTrue(cuda.capacity_profile and cuda.compact_prepare)

    def test_vscode_capacity_tasks_use_the_same_defaults_as_the_example(self):
        root = Path(__file__).resolve().parents[2]
        example = FieldConfig.model_validate_json((root / "config/examples/field-cameras.json").read_bytes())
        self.assertEqual(inference_profile(example), {
            "requests": 3, "batch_size": 1, "compact_prepare": True, "crossing_review": False,
        })
        self.assertTrue(example.capacity_profile)
        tasks = json.loads((root / ".vscode/tasks.json").read_bytes())["tasks"]
        levels = []
        for task in tasks:
            if not task["label"].startswith("Test HSR Capacity ("):
                continue
            argv = task["args"]
            flags = argv[argv.index("${workspaceFolder}/scripts/field-pilot.py") + 1:]
            args = self.parse_args(flags)
            self.assertFalse({"--requests", "--capacity-profile", "--compact-prepare"} & set(flags))
            self.assertEqual(inference_profile(args), inference_profile(example))
            self.assertTrue(args.hsr and args.analysis and args.capacity_profile)
            self.assertEqual((args.width, args.segment_seconds), (1920, 5))
            levels.extend(args.levels)
        self.assertCountEqual(levels, [8, 9, 10, 22])

    def test_single_request_and_experimental_profiles_are_explicit(self):
        args = self.parse_args(["--analysis", "--requests", "1"])
        self.assertEqual((args.requests, args.batch_size, args.crossing_review), (1, 1, False))
        args = self.parse_args(["--analysis", "--batch-size", "4", "--crossing-review"])
        self.assertEqual((args.requests, args.batch_size, args.crossing_review), (2, 4, True))
        self.assertFalse(args.compact_prepare)

    def test_qualification_task_is_local_and_scene_trial_is_per_camera(self):
        tasks = json.loads((Path(__file__).resolve().parents[2] / ".vscode/tasks.json").read_bytes())["tasks"]
        task, = [t for t in tasks if t["label"].startswith("Test Worker and Camera Readiness")]
        args = self.parse_args(task["args"][7:])
        self.assertTrue(args.desktop and args.loopback_worker and args.qualify and args.analysis)
        self.assertEqual((args.levels, args.width, args.dense_recovery), ([10], 1920, ["cam05"]))
        baseline = self.parse_args(["--analysis"])
        self.assertFalse(baseline.qualify or baseline.loopback_worker or baseline.dense_recovery)

    def test_desktop_replay_never_accepts_network_workers_or_cameras(self):
        isolated = run_path(str(Path(__file__).resolve().parents[2] / "scripts/desktop_validation.py"))["isolated_config"]
        settings = {"cameras": [dict(camera_id="cam01", name="test", main="rtsp://127.0.0.1:25555/main")]}
        self.assertTrue(isolated(FieldConfig(**settings)))
        settings.update(local_worker=False, workers=[dict(worker_id="testnode", ssh_alias="loopback")])
        self.assertTrue(isolated(FieldConfig(**settings)))
        settings["workers"][0]["ssh_alias"] = "field01"
        self.assertFalse(isolated(FieldConfig(**settings)))
        settings["workers"][0]["ssh_alias"] = "loopback"
        settings["cameras"][0]["sub"] = "rtsp://192.168.0.1:554/sub"
        self.assertFalse(isolated(FieldConfig(**settings)))

    def test_invalid_workloads_rejected_before_writing_any_fixture(self):
        for flags in (
            ["--qualify"],
            ["--qualify", "--desktop", "--levels", "10", "--width", "1920", "--fault"],
            ["--dense-recovery", "cam01"],
            ["--hsr-precision", "cam01"],
            ["--parallel-precision", "cam01"],
            ["--overhead-precision", "cam01"],
            ["--analysis", "--parallel-precision", "cam01", "--dense-precision", "cam01"],
            ["--analysis", "--overhead-precision", "cam01", "--hsr-precision", "cam01"],
            ["--analysis", "--dense-recovery", "cam01", "--hsr-precision", "cam01"],
            ["--analysis", "--levels", "2", "--dense-recovery", "cam03"],
            ["--analysis", "--dense-recovery", "cam01", "--dense-recovery", "cam01"],
            ["--analysis", "--dense-recovery", "cam01", "--batch-size", "4"],
            ["--analysis", "--dense-recovery", "cam01", "--crossing-review"],
            ["--batch-size", "2"],
            ["--requests", "4"],
            ["--requests", "3", "--no-capacity-profile"],
            ["--batch-size", "4", "--compact-prepare"],
            ["--detector-backend", "cuda", "--requests", "3"],
            ["--levels", "two"],
            ["--levels", "23"],
            ["--hsr"],
            ["--hsr", "--analysis", "--levels", "2,4"],
            ["--hsr", "--analysis", "--levels", "2", "--sources-only"],
            ["--hsr", "--analysis", "--levels", "2", "--seconds", "601"],
        ):
            with self.subTest(flags=flags), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                self.parse_args(flags)
