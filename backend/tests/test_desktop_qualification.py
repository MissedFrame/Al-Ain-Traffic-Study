"""Camera qualification policy with simulated clocks, measurements and sealed media."""
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from traffic_api import desktop_qualification as q
from traffic_api import desktop_endurance as e


def measurement(main=True):
    return dict(width=1920 if main else 320, height=1080 if main else 180, h264=True,
                frames=51 if main else 11, media_seconds=2.0, fps=25 if main else 5,
                max_gap_seconds=.04 if main else .2)


class Clock:
    tick = 0

    def time(self):
        return 1_800_000_000 + self.tick

    def monotonic(self):
        return self.tick

    def sleep(self, seconds):
        self.tick += seconds

    def iso(self, offset=0):
        return datetime.fromtimestamp(self.time() + offset, timezone.utc).isoformat()


class QualificationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "campaign"
        self.home.mkdir()
        self.clock = Clock()
        self.enterContext(patch.object(q, "time", self.clock))
        self.enterContext(patch.object(e, "time", self.clock))
        self.disk = self.enterContext(patch.object(e.shutil, "disk_usage")).return_value
        self.disk.free = 2 * 1024**4
        self.enterContext(patch.object(e, "TOOLS", {}))
        self.read = self.enterContext(patch.object(
            q, "_measure", side_effect=lambda url, sample: measurement(url.endswith("/main"))
        ))
        self.spec = dict(camera_id="cam01", name="Private Location", main="rtsp://reader:SECRET@10.1.1.1/main",
                         sub="rtsp://reader:SECRET@10.1.1.1/sub", line=[.1, .2, .8, .9],
                         calibration_id="CAL-1", clock_offset_ms=-5, sync_checked_at=self.clock.iso(-60),
                         sync_uncertainty_ms=1)
        self.save()
        self.probe_path = self.root / "probe.json"
        self.watch_path = self.root / "watch.json"

    def save(self, **options):
        data = dict(cameras=[self.spec], shift_hours=25)
        data.update(options)
        (self.home / "cameras.json").write_text(json.dumps(data))

    def sample(self):
        t = self.clock.tick
        return dict(online=True, cameras=[dict(
            camera_id="cam01", state="recording", desired_running=True, epoch="epoch", shift_id="shift",
            bytes=1000 + t * 100, last_frame_at=self.clock.iso(), preview=True, preview_at=self.clock.iso(),
            segments=1 + t // 5, free_bytes=self.disk.free, gaps=0, callback_errors=0, restarts=0,
            until=1_801_000_000, analysis=dict(enabled=True, failed=0, pending=0, backlog_seconds=0,
                                              frames=t * 25, result_delay_seconds=3),
        )])

    def evidence(self, seconds=e.DAY, physical=True):
        if not physical:
            self.spec.update(main="rtsp://127.0.0.1:12345/main", sub="rtsp://127.0.0.1:12345/sub")
            self.save()
        self.probe = q.probe(self.home, sample=2, physical_confirmed=physical, seconds=seconds)
        self.clock.sleep(3)
        boundary = dict(width=1920, height=1080, fps=25.0, full_hd_25=True)
        archive = dict(full_hd_25=True, indexed_segments=seconds // 5 + 1, indexed_seconds=seconds,
                       probes=[boundary, boundary.copy()])
        with (patch.object(e, "status", side_effect=lambda home: self.sample()),
              patch.object(e, "_head", return_value=0), patch.object(e, "_archive_check", return_value=archive)):
            self.watch = e.watch(self.home, seconds=seconds, interval=30, physical_confirmed=physical)

    def assess(self):
        self.probe_path.write_text(json.dumps(self.probe))
        self.watch_path.write_text(json.dumps(self.watch))
        self.read.reset_mock()
        result = q.assess(self.home, self.probe_path, self.watch_path)
        self.read.assert_not_called()
        return result

    def test_simulated_clock_full_day_requires_both_confirmations_and_same_deployment(self):
        self.evidence()
        self.assertFalse(self.probe["qualified_24h_capture"])
        self.assertTrue(self.assess()["qualified_24h_live"])
        for report in (self.probe, self.watch):
            report["physical_confirmed"] = False
            with self.assertRaises(ValueError):
                self.assess()
            report["physical_confirmed"] = True
        for changed in (dict(sub="rtsp://10.1.1.1/other"), dict(main="rtsp://10.1.1.1/other"),
                        dict(line=[.01, .2, .8, .9]), dict(sync_uncertainty_ms=99)):
            self.save(cameras=[dict(self.spec, **changed)])
            with self.assertRaises(ValueError):
                self.assess()

    def test_loopback_never_earns_a_physical_pass(self):
        self.evidence(physical=False)
        self.assertTrue(self.assess()["live_analysis_passed"])
        self.watch.update(qualified_24h_live=True, qualified_24h_capture=True)
        self.assertFalse(self.assess()["qualified_24h_capture"])
        self.assertFalse(self.assess()["qualified_24h_live"])
        self.watch.update(physical_confirmed=True, source="private_network")
        with self.assertRaises(ValueError):
            self.assess()

    def test_short_physical_trial_stays_unqualified(self):
        self.evidence(seconds=60)
        self.assertTrue(self.assess()["capture_passed"])
        self.assertFalse(self.assess()["qualified_24h_capture"])
        self.watch["requested_seconds"] = e.DAY
        self.assertFalse(self.assess()["capture_passed"])

    def test_mixed_and_unconfirmed_sources_refused_before_any_stream_opens(self):
        with self.assertRaises(ValueError):
            q.probe(self.home)
        self.spec.update(sub="rtsp://127.0.0.1:12345/sub")
        self.save()
        for physical in (False, True):
            with self.assertRaises(ValueError):
                q.probe(self.home, physical_confirmed=physical)
        self.spec.update(main="rtsp://127.0.0.1:12345/main")
        self.save()
        with self.assertRaises(ValueError):
            q.probe(self.home, physical_confirmed=True)
        self.read.assert_not_called()

    def test_disk_budget_and_shift_margin_protect_full_day(self):
        self.disk.free = 2**30
        data = q.probe(self.home, sample=2, physical_confirmed=True)
        self.assertTrue(data["streams_passed"])
        self.assertFalse(data["ready_for_watch"])
        self.assertIn("insufficient_archive_budget", data["preflight"]["issues"])
        self.disk.free = data["preflight"]["required_bytes"]
        data = q.probe(self.home, sample=2, physical_confirmed=True)
        self.assertTrue(data["preflight"]["preflight_passed"])
        self.assertIn("insufficient_full_shift_budget", data["issues"])
        self.disk.free = 2 * 1024**4
        self.save(shift_hours=24)
        data = q.probe(self.home, sample=2, physical_confirmed=True)
        self.assertFalse(data["ready_for_watch"])
        self.assertIn("insufficient_shift_margin", data["issues"])
        self.save()
        self.evidence()
        for report in (self.probe, self.watch):
            old = report["preflight"].copy()
            for key in ("duration_seconds", "required_bytes", "archive_free_bytes"):
                report["preflight"][key] = 1
                self.assertFalse(self.assess()["qualified_24h_capture"])
                report["preflight"].update(old)

    def test_clock_measurements_and_geometry_required(self):
        for key, value, issue in (
            ("calibration_id", None, "missing_calibration"), ("line", None, "missing_counting_geometry"),
            ("clock_offset_ms", None, "missing_clock_measurement"),
            ("sync_checked_at", self.clock.iso(1), "clock_outside_window"),
            ("sync_checked_at", self.clock.iso(-2 * e.DAY - 1), "clock_outside_window"),
            ("sync_uncertainty_ms", 101, "clock_uncertainty_too_high"),
        ):
            self.save(cameras=[dict(self.spec, **{key: value})])
            data = q.probe(self.home, sample=2, physical_confirmed=True)
            self.assertFalse(data["ready_for_watch"])
            self.assertIn(issue, data["cameras"]["cam01"]["site_issues"])

    def test_stale_future_or_reversed_evidence_fails(self):
        self.evidence()
        for begin, end in ((-7200, -3600), (2, 1), (1, 10)):
            self.probe.update(start_utc=self.clock.iso(begin - e.DAY - 3), end_utc=self.clock.iso(end - e.DAY - 3))
            self.assertIn("stale_or_out_of_order_evidence", self.assess()["issues"])
        self.watch["start_utc"] = self.clock.iso(1)
        self.assertFalse(self.assess()["qualified_24h_capture"])

    def test_claimed_success_cannot_hide_bad_archive_capture_or_analysis(self):
        self.evidence()
        baseline = deepcopy(self.watch)
        for change in (dict(gaps_added=1), dict(restarts=1), dict(preview_misses=1), dict(media={}),
                       dict(segments_added=0), dict(min_free_bytes=0), dict(samples=2)):
            self.watch = deepcopy(baseline)
            self.watch["cameras"]["cam01"].update(change)
            self.assertFalse(self.assess()["qualified_24h_capture"])
        self.watch = deepcopy(baseline)
        self.watch["cameras"]["cam01"]["media"]["probes"][0]["width"] = 640
        self.assertFalse(self.assess()["qualified_24h_capture"])
        for change in (dict(frames_added=1), dict(max_delay_seconds=61), dict(max_backlog_seconds=61),
                       dict(analysis_issues={"private detail": "SECRET"})):
            self.watch = deepcopy(baseline)
            self.watch["cameras"]["cam01"].update(change)
            data = self.assess()
            self.assertTrue(data["qualified_24h_capture"])
            self.assertFalse(data["qualified_24h_live"])
            self.assertNotIn("SECRET", json.dumps(data))
        self.watch.update(interrupted=True)
        self.assertFalse(self.assess()["qualified_24h_capture"])

    def test_stream_decoding_failures_are_local_and_sanitized(self):
        for kind, change in (("main", dict(width=640)), ("main", dict(max_gap_seconds=.08)),
                             ("main", dict(h264=False)), ("main", dict(fps=24.5)),
                             ("sub", dict(frames=1)), ("sub", dict(error="SECRET"))):
            row = dict(main=measurement(), sub=measurement(False))
            row[kind].update(change)
            issues = q._stream_issues(row, 2)
            self.assertTrue(issues)
            self.assertNotIn("SECRET", json.dumps(issues))
        self.evidence()
        self.probe["cameras"]["cam01"]["main"]["frames"] = 0
        self.assertFalse(self.assess()["qualified_24h_capture"])

    def test_no_addresses_in_reports_and_no_userinfo_in_binding(self):
        self.evidence(seconds=60)
        output = json.dumps([self.probe, self.watch, self.assess()])
        for value in ("SECRET", "10.1.1.1", "rtsp", "Private Location", "CAL-1"):
            self.assertNotIn(value, output)
        self.spec["main"] = "rtsp://another:OTHER@10.1.1.1/main"
        self.save()
        self.assertTrue(self.assess()["capture_passed"])

    def test_no_contact_for_invalid_limits_or_unsafe_destination(self):
        for options in (dict(sample=0), dict(sample=31), dict(parallel=11), dict(seconds=0), dict(seconds=700000)):
            with self.assertRaises(ValueError):
                q.probe(self.home, physical_confirmed=True, **options)
        cli = runpy.run_path(str(q.ROOT / "scripts/desktop-qualify.py"))["main"]
        self.probe_path.write_text("keep me")
        for path in (self.home / "probe.json", self.probe_path, self.root / "invalid.log"):
            argv = ["desktop-qualify.py", "probe", "--physical-confirmed", "--home", str(self.home), "--report", str(path)]
            logs = StringIO()
            with patch.object(sys, "argv", argv), redirect_stderr(logs), redirect_stdout(logs):
                self.assertEqual(cli(), 2)
            self.assertNotIn("SECRET", logs.getvalue())
        self.assertEqual(self.probe_path.read_text(), "keep me")
        self.read.assert_not_called()

    def test_configuration_change_during_probe_rejected(self):
        cfg = q.load_config(self.home)
        changed = cfg.model_copy(update={"reserve_gib": 123})
        with patch.object(q, "load_config", side_effect=[cfg, changed]), self.assertRaises(ValueError):
            q.probe(self.home, sample=2, physical_confirmed=True)

    def test_malformed_evidence_refused(self):
        self.evidence(seconds=60)
        self.assess()
        for raw in ('{"mode": "probe", "mode": "probe"}', "[]" * 600000):
            self.probe_path.write_text(raw)
            with self.assertRaises(ValueError):
                q.assess(self.home, self.probe_path, self.watch_path)
        self.watch["duration_seconds"] = float("nan")
        with self.assertRaises(ValueError):
            self.assess()

    def maintenance(self, *arguments, sid="S-1-5-21-100"):
        from traffic_api import desktop_access

        command = runpy.run_path(str(q.ROOT / "scripts/workstation-tools.py"))["main"]
        logs = StringIO()
        with (patch.dict(command.__globals__, STATE=self.root / "private-state", DATA=self.root),
              patch.object(sys, "argv", ["workstation-tools.py", *map(str, arguments)]),
              patch.object(desktop_access, "windows_identity", return_value=(sid, "Test Account")),
              redirect_stderr(logs), redirect_stdout(logs)):
            try:
                code = command()
            except SystemExit as exc:
                code = exc.code
        self.assertNotIn("SECRET", logs.getvalue())
        return code

    def test_installed_actions_need_confirmation_and_operate_permission(self):
        self.assertEqual(self.maintenance("probe", self.home, self.probe_path), 2)
        self.assertFalse(self.probe_path.exists())
        self.assertEqual(self.maintenance("probe", self.home, self.probe_path, "--physical-confirmed",
                                          sid="S-1-5-21-101"), 1)
        with self.assertRaises(ValueError):
            self.maintenance("probe", self.home, self.probe_path, "--seconds", "8")
        with self.assertRaises(ValueError):
            self.maintenance("assess", self.home, self.probe_path, "--physical-confirmed")
        self.read.assert_not_called()
        self.assertFalse(self.probe_path.exists())

    def test_installed_probe_watch_assess_and_audit_with_isolated_accounts(self):
        self.evidence()
        self.clock.tick = 0
        self.read.side_effect = lambda url, sample: dict(
            measurement(url.endswith("/main")), media_seconds=sample,
            frames=1 + sample * (25 if url.endswith("/main") else 5))
        self.assertEqual(self.maintenance("preflight", self.home, self.root / "plan.json"), 0)
        self.assertEqual(self.maintenance("probe", self.home, self.probe_path, "--physical-confirmed"), 0)
        with patch.object(e, "watch", return_value=self.watch) as watch:
            self.assertEqual(self.maintenance("watch", self.home, self.watch_path, "--physical-confirmed"), 0)
            self.assertIs(watch.call_args.kwargs["physical_confirmed"], True)
        self.clock.tick = 3 + e.DAY
        self.read.reset_mock()
        result = self.root / "assessment.json"
        self.assertEqual(self.maintenance("assess", self.home, result, self.probe_path, self.watch_path), 0)
        self.read.assert_not_called()
        self.assertTrue(json.loads(result.read_text())["qualified_24h_live"])
        db = sqlite3.connect(self.root / "private-state/access/accounts.sqlite3")
        try:
            events = db.execute("SELECT action FROM events WHERE outcome='success' ORDER BY id").fetchall()
        finally:
            db.close()
        self.assertEqual([r[0] for r in events], ["maintenance.preflight", "maintenance.probe.physical",
                                                "maintenance.watch.physical", "maintenance.assess"])


class DecoderBoundaryTests(unittest.TestCase):
    def test_only_clean_untimed_initial_keyframe_can_precede_a_full_sample(self):
        def frame(stamp, key=False, corrupt=False):
            return SimpleNamespace(time=stamp, key_frame=key, is_corrupt=corrupt, width=1920, height=1080)

        av = MagicMock()
        source = av.open.return_value.__enter__.return_value
        source.streams.video[0].codec_context.name = "h264"
        frames = [frame(i / 25) for i in range(51)]
        with patch.dict(sys.modules, av=av):
            source.decode.return_value = [frame(None, True), *frames]
            self.assertEqual(q._decode("simulation", 2), measurement())
            self.assertEqual(av.open.call_args.kwargs["options"]["rtsp_transport"], "tcp")
            for sample in ([frame(None, True), *frames[:-1]], [frame(None), *frames],
                           [frame(None, True, True), *frames], [frame(0), frame(None, True), *frames],
                           [frame(0), frame(0), *frames], [frame(0), frame(.04, corrupt=True), *frames]):
                source.decode.return_value = sample
                with self.assertRaises(ValueError):
                    q._decode("simulation", 2)

    def test_credentials_stay_off_command_line_and_errors_are_sanitized(self):
        url = "rtsp://user:TOPSECRET@10.0.0.1/main?key=sensitive"
        with patch.object(q, "python_command", return_value=["python", "worker"]), patch.object(q.subprocess, "run") as run:
            run.return_value.stdout = json.dumps(dict(measurement(), unexpected=url)).encode()
            self.assertEqual(q._measure(url, 2), measurement())
            self.assertNotIn("TOPSECRET", str(run.call_args.args))
            self.assertEqual(json.loads(run.call_args.kwargs["input"])["url"], url)
            self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
            run.side_effect = subprocess.CalledProcessError(1, url, stderr=url)
            self.assertEqual(q._measure(url, 2), dict(error="connection_or_decode_failed"))
            run.side_effect = subprocess.TimeoutExpired(url, 1)
            self.assertEqual(q._measure(url, 2), dict(error="timeout"))
            run.reset_mock()
            self.assertEqual(q._measure(None, 2), dict(error="not_configured"))
            run.assert_not_called()
