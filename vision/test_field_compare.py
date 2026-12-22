"""Exercise the profile comparison with real field state, fake source and simulated inference only."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_async_inference import FakeDetector
from test_field_worker import Container, analyze, worker
from test_field_inference import Batches
from vision.field_worker import FieldEngine

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/field-compare.py"
SPEC = importlib.util.spec_from_file_location("field_comparison", SCRIPT)
compare = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(compare)


class FieldComparisonTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(compare.sys, "prefix", str(compare.ROOT / "vision-openvino/.venv")))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.root / "fixture.mp4"
        self.path.write_bytes(bytes([1] * 21))
        self.info = dict(
            name=self.path.name,
            sha256=compare.digest(self.path),
            declared_frames=21,
            duration_seconds=21 / 25,
        )
        self.line = [0.03, 0.5, 0.97, 0.5]

    def fake_engine(self, **profile):
        def detected(captured, detector, tracker, ids, session):
            row = analyze(captured, detector, tracker, ids, session)
            row.metadata.update(source_time=captured.source_time, width=32, height=24)
            return row

        return FieldEngine(
            FakeDetector(),
            Batches(),
            SimpleNamespace(LatestFrameReader=worker.LatestFrameReader, analyze_frame=detected),
            SimpleNamespace(open=lambda stream, **kw: nullcontext(Container(stream))),
            **profile,
        )

    def test_cli_reverses_order_and_preserves_default_tracking(self):
        output = self.root / "results.json"
        args = [
            "--profiles",
            "default,four",
            "--input",
            str(self.path),
            "--output",
            str(output),
            "--repeats",
            "2",
        ]
        with (
            patch.dict(os.environ),
            patch.object(compare, "inspect_clip", return_value=(self.path, self.info)),
            patch.object(compare, "load_engine", side_effect=self.fake_engine) as load,
            patch.object(compare, "digest", return_value="0" * 64),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            compare.cli(args)
            self.assertEqual(load.call_count, 4)
            with self.assertRaises(SystemExit):
                compare.cli(args)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertTrue(report["all_parity_checks_passed"])
        self.assertEqual(report["schedule"], [["default", "four"], ["four", "default"]])
        self.assertEqual(len(report["runs"]), 4)
        self.assertEqual(len({r["tracking_sha256"] for r in report["runs"]}), 1)
        self.assertEqual(report["runs"][0]["crossing_counts"]["LV"], 1)
        self.assertIn("precision", report["unavailable_metrics"])
        self.assertTrue(report["missing_labels"])

    def test_missing_frames_and_label_drift_cannot_pass(self):
        engine = self.fake_engine()
        self.addCleanup(engine.close)
        with self.assertRaisesRegex(ValueError, "Missing"):
            compare.run_clip(engine, self.path, dict(self.info, declared_frames=22), self.line)
        row = compare.run_clip(engine, self.path, self.info, self.line)
        a = dict(row, repeat=1, input_index=0, profile="default")
        b = dict(a, profile="four", reasons={"test": 1})
        c = dict(a, profile="single", crossings_sha256="0" * 64)
        compare.compare([a, b, c])
        self.assertTrue(a["matches_default"])
        self.assertFalse(b["parity"]["reasons"])
        self.assertFalse(c["parity"]["crossings_sha256"])
        self.assertFalse(b["matches_default"] or c["matches_default"])

    def test_hash_normalizes_session_only(self):
        def stamp(session, box):
            h = compare.TrackingHash()
            h.record(
                dict(
                    session_id=session,
                    frame_id=1,
                    source_time=dict(pts=10, time_base="1/25"),
                    width=20,
                    height=15,
                    objects=[dict(track_id=session + ":1", label="car", box=box)],
                    tracking=dict(ended_ids=[session + ":3"]),
                )
            )
            return h.value.hexdigest()

        self.assertEqual(stamp("a", [0, 0, 1, 1]), stamp("b", [0, 0, 1, 1]))
        self.assertNotEqual(stamp("a", [0, 0, 1, 1]), stamp("a", [0, 0, 1, 0.99]))

    def test_dry_run_does_not_load_models(self):
        with (
            patch.object(compare, "inspect_clip", return_value=(self.path, self.info)),
            patch.object(compare, "load_engine") as load,
            redirect_stdout(StringIO()) as out,
        ):
            compare.cli(["--dry-run"])
        load.assert_not_called()
        plan = json.loads(out.getvalue())
        self.assertEqual(len(plan["inputs"]), 2)
        self.assertEqual(len(plan["schedule"]), 3)
        self.assertEqual(plan["schedule"][0], ["default", "previous"])
        self.assertEqual(plan["profiles"]["default"], dict(batch_size=1, requests=3, crossing_review=False, compact_prepare=True))
        self.assertEqual(plan["profiles"]["previous"], dict(batch_size=1, requests=2, crossing_review=False))
        self.assertEqual(compare.profile_options("single"), dict(batch_size=1, requests=1, crossing_review=False))
        self.assertEqual(len(set(compare.PROFILES.values())), len(compare.PROFILES))
        self.assertFalse(plan["hsr"])

    def test_comparison_alias_and_duplicate_guard(self):
        with (
            patch.object(compare, "inspect_clip", return_value=(self.path, self.info)),
            patch.object(compare, "load_engine") as load,
            redirect_stderr(StringIO()),
            redirect_stdout(StringIO()) as out,
        ):
            compare.cli(["--profiles", "compact-three,async,single", "--dry-run", "--hsr", "--repeats", "1"])
            with self.assertRaises(SystemExit):
                compare.cli(["--profiles", "default,compact-three"])
            with self.assertRaises(SystemExit):
                compare.cli(["--profiles", "default,previous,async"])
        load.assert_not_called()
        plan = json.loads(out.getvalue())
        self.assertTrue(plan["hsr"])
        self.assertEqual(plan["schedule"], [["default", "previous", "single"]])
        self.assertEqual(compare.profile_options("async"), compare.profile_options("previous"))
        self.assertEqual(compare.profile_options("compact-three"), compare.profile_options("default"))

    def test_capacity_dry_run_shows_separate_detector_environments(self):
        profiles = ["default", "previous", "compact", "compact-cuda"]
        with (
            patch.object(compare, "inspect_clip", return_value=(self.path, self.info)),
            patch.object(compare, "load_engine") as load,
            patch.object(compare, "cuda_command") as launch,
            redirect_stdout(StringIO()) as output,
        ):
            compare.cli(["--profiles", ",".join(profiles), "--repeats", "2", "--dry-run", "--hsr"])
        plan = json.loads(output.getvalue())
        load.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(plan["schedule"], [profiles, profiles[::-1]])
        self.assertEqual([plan["runtimes"][name] for name in profiles], ["vision-openvino"] * 3 + ["vision-gpu"])
        base = dict(batch_size=1, requests=2, crossing_review=False)
        self.assertEqual(plan["profiles"], {
            "default": dict(base, compact_prepare=True, requests=3),
            "previous": base,
            "compact": dict(base, compact_prepare=True),
            "compact-cuda": dict(base, compact_prepare=True, requests=1, detector_backend="cuda"),
        })

    def test_cuda_and_openvino_cannot_use_each_others_environment(self):
        clips = [(self.path, self.info)]
        with patch.object(compare, "load_engine") as load:
            with self.assertRaisesRegex(RuntimeError, "vision-gpu"):
                compare.run_profile("compact-cuda", clips, self.line, True)
            with patch.object(compare.sys, "prefix", str(compare.ROOT / "vision-gpu/.venv")):
                with self.assertRaisesRegex(RuntimeError, "vision-openvino"):
                    compare.run_profile("default", clips, self.line, True)
            load.assert_not_called()
        with patch.object(compare, "ROOT", self.root), self.assertRaisesRegex(RuntimeError, "Install vision-gpu"):
            compare.cuda_command()

    def test_capacity_profiles_compare_with_same_repeat_and_input_isolated_cuda(self):
        output = self.root / "capacity.json"
        profiles = ["default", "previous", "compact", "compact-cuda"]
        process = Mock(returncode=0)
        job = Mock()
        launches = []

        def child(payload):
            stream = StringIO()
            with patch.object(compare.sys, "prefix", str(compare.ROOT / "vision-gpu/.venv")):
                compare.cuda_child(StringIO(payload.decode()), stream)
            return stream.getvalue().encode(), None

        def load(**options):
            launches.append((Path(compare.sys.prefix).parent.name, options))
            return self.fake_engine(**options)

        process.communicate.side_effect = child
        with (
            patch.dict(os.environ),
            patch.object(compare, "cuda_command", return_value=["isolated-test-gpu"]),
            patch.object(compare, "ProcessJob", return_value=job),
            patch.object(compare.subprocess, "Popen", return_value=nullcontext(process)) as launch,
            patch.object(compare, "inspect_clip", return_value=(self.path, self.info)),
            patch.object(compare, "load_engine", side_effect=load),
            patch.object(compare, "digest", return_value="0" * 64),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            compare.cli(["--profiles", *profiles, "--hsr", "--repeats", "2", "--output", str(output)])
        report = json.loads(output.read_text())
        self.assertEqual(launch.call_count, 2)
        self.assertEqual(job.close.call_count, 2)
        self.assertTrue(report["all_parity_checks_passed"])
        self.assertEqual(len(report["runs"]), 16)
        self.assertEqual([row["profile"] for row in report["models"]], profiles + profiles[::-1])
        for runtime, options in launches:
            self.assertEqual(runtime == "vision-gpu", options.get("detector_backend") == "cuda")
        for row in report["runs"]:
            self.assertEqual(row["effective_profile"], report["profiles"][row["profile"]])
            self.assertTrue(row["parity"]["uvh_frames_sha256"])
            self.assertTrue(row["parity"]["gate_events_sha256"])

    def test_cuda_rejects_changed_media_incorrect_profile_and_child_failure(self):
        request = dict(paths=[str(self.path)], inputs=["0" * 64], line=self.line, hsr=True)
        with (
            patch.object(compare.sys, "prefix", str(compare.ROOT / "vision-gpu/.venv")),
            patch.object(compare, "inspect_clip", return_value=(self.path, self.info)),
            patch.object(compare, "load_engine") as load,
            self.assertRaisesRegex(ValueError, "inputs changed"),
        ):
            compare.cuda_child(StringIO(json.dumps(request)), StringIO())
        load.assert_not_called()
        process = Mock(returncode=0)
        response = dict(
            profile="compact-cuda", runtime="vision-gpu", inputs=[self.info["sha256"]],
            runs=[dict(effective_profile=compare.profile_options("default"))],
        )
        process.communicate.return_value = json.dumps(response).encode(), None
        with (
            patch.object(compare, "cuda_command", return_value=["isolated-test-gpu"]),
            patch.object(compare, "ProcessJob"),
            patch.object(compare.subprocess, "Popen", return_value=nullcontext(process)),
        ):
            with self.assertRaisesRegex(RuntimeError, "inconsistent"):
                compare.isolated_cuda([(self.path, self.info)], self.line, True)
            process.returncode = 1
            with self.assertRaisesRegex(RuntimeError, "fallback is disabled"):
                compare.isolated_cuda([(self.path, self.info)], self.line, True)

    def test_two_clip_hsr_compares_identical_movements_across_request_settings(self):
        output = self.root / "hsr.json"
        with (
            patch.dict(os.environ),
            patch.object(compare, "inspect_clip", return_value=(self.path, self.info)),
            patch.object(compare, "load_engine", side_effect=self.fake_engine) as load,
            patch.object(compare, "digest", return_value="0" * 64),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            compare.cli(["--hsr", "--repeats", "1", "--output", str(output)])
        report = json.loads(output.read_text())
        self.assertTrue(report["all_parity_checks_passed"])
        self.assertEqual([c.kwargs["requests"] for c in load.call_args_list], [3, 2])
        self.assertEqual([c.kwargs["compact_prepare"] for c in load.call_args_list], [True, False])
        self.assertEqual([c.kwargs["batch_size"] for c in load.call_args_list], [1, 1])
        self.assertEqual([r["survey"]["kind"] for r in report["runs"]], ["turning", "weaving"] * 2)
        for row in report["runs"]:
            self.assertTrue(row["parity"]["movements_sha256"])
            self.assertTrue(row["parity"]["movement_quality"])
