"""Private temporary recording fixtures only. Never connect to a live relay."""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from traffic_api.field_media_archive import Archive, _probe, iter_gaps
from traffic_api.field_recorder import FieldRecorder
from traffic_api.study_recorder import _lock


def wait_for(predicate, timeout=7):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for local recording fixture")


def tool(name):
    bundled = Path(__file__).resolve().parents[2] / ".toolchain" / "ffmpeg" / "bin" / (name + ".exe")
    return str(bundled) if bundled.is_file() else shutil.which(name)


class FieldRecorderTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(TemporaryDirectory())
        self.root = Path(self.temp).resolve()
        self.seen = []
        self.owner = self.recorder(on_segment=lambda camera, segment: self.seen.append((camera, segment)))

    def recorder(self, **options):
        recorder = FieldRecorder(self.root, **options)
        self.addCleanup(recorder.close)
        return recorder

    def stub(self, recorder, command):
        # Do not let FFmpeg open a device, file source or any network resource.
        recorder._command = lambda cid: [sys.executable, "-I", "-S", "-c", command]

    def test_fixed_loopback_only_and_packet_copy(self):
        recorder = self.recorder(port=18777)
        for index in range(1, 23):
            cid = f"cam{index:02d}"
            args = recorder._command(cid)
            self.assertEqual(args[args.index("-i") + 1], f"rtsp://127.0.0.1:18777/{cid}/main")
            self.assertEqual(args[args.index("-c:v") + 1], "copy")
            self.assertNotIn("-thread_queue_size", args[:args.index("-i")])
            self.assertLess(args.index("-buffer_size"), args.index("-i"))
            self.assertEqual(args[args.index("-buffer_size") + 1], "2097152")
            self.assertEqual(args[args.index("-segment_time") + 1], "5")
            self.assertIn("-an", args)
            self.assertTrue(args[-1].endswith(".mp4.part"))
        for key in ("cam00", "cam23", "cam1", "../cam01", "cam01/test", 1):
            with self.assertRaises(ValueError):
                recorder.start(key)
        for kwargs in (
            dict(port=0),
            dict(port="8554"),
            dict(min_free_bytes=-1),
            dict(segment_seconds=1),
            dict(segment_seconds=61),
            dict(timeout_seconds=float("nan")),
        ):
            with self.assertRaises(ValueError):
                FieldRecorder(self.root, **kwargs)
        self.assertFalse(list(self.root.iterdir()))

    def test_only_complete_rows_are_published_and_delivery_is_idempotent(self):
        directory = self.root / "cam01"
        directory.mkdir()
        with patch("traffic_api.field_media_archive._probe", return_value=(2.0, False, 0.0)):
            with self.owner._archive(self.owner._sources["cam01"], directory) as archive:
                folder = archive.begin()
                partial = folder / "segment-000000000.mp4.part"
                partial.write_bytes(b"closed")
                listing = folder / "segments.csv"
                entry = partial.name + ",0,2"
                listing.write_text(entry)
                archive.collect()
                self.assertEqual(self.seen, [])
                listing.write_text((entry + "\n") * 2)
                archive.collect()
                archive.collect()
                self.assertFalse(partial.exists())
                self.assertEqual(len(self.seen), 1)
                camera, segment = self.seen[0]
                self.assertEqual(camera, "cam01")
                self.assertEqual(segment["sequence"], 0)
                self.assertEqual(segment["sha256"], hashlib.sha256(b"closed").hexdigest())
                self.assertEqual(Path(segment["path"]).read_bytes(), b"closed")
                self.assertIsNotNone(datetime.fromisoformat(segment["started_at"]).utcoffset())
                # Simulate owner failure after catalog commit, before epoch close.
            state = self.owner.recover("cam01")
            self.assertEqual((state["segments"], state["bytes"], state["gaps"]), (1, 6, 1))
            self.assertEqual(list(self.owner.iter_segments("cam01")), [segment])
            self.owner.recover("cam01")
            self.assertEqual(len(self.seen), 1)

    def test_crash_after_rename_then_valid_unlisted_tail_and_incomplete_media(self):
        directory = self.root / "cam01"
        directory.mkdir()
        with Archive(directory, "ffprobe", self.fail) as archive:
            folder = archive.begin()
            (folder / "segment-000000000.mp4").write_bytes(b"first")
            (folder / "segments.csv").write_text("segment-000000000.mp4.part,0,2\nsegment-")
            (folder / "segment-000000001.mp4.part").write_bytes(b"last")
            damaged = folder / "segment-000000002.mp4.part"
            damaged.write_bytes(b"incomplete")
        with patch(
            "traffic_api.field_media_archive._probe",
            side_effect=[(2.0, False, 0.0), (2.0, False, 0.0), ValueError()],
        ):
            self.owner.recover("cam01")
            self.owner.recover("cam01")
        segments = list(self.owner.iter_segments("cam01"))
        self.assertEqual(segments, [row for _, row in self.seen])
        self.assertEqual([row["sequence"] for row in segments], [0, 1])
        self.assertTrue(damaged.exists())
        with sqlite3.connect(directory / "archive.sqlite3") as db:
            gaps = {row[0] for row in db.execute("SELECT reason FROM gaps")}
        db.close()
        self.assertTrue({"interrupted", "unlisted_tail", "missing_or_invalid_media"}.issubset(gaps))
        Path(segments[0]["path"]).write_bytes(b"replaced-media")
        with self.assertRaisesRegex(ValueError, "changed"):
            list(self.owner.iter_segments("cam01"))

    def test_each_durable_commit_updates_dashboard_before_catalog_callback(self):
        directory = self.root / "cam01"
        directory.mkdir()
        with Archive(directory, "ffprobe", self.fail) as archive:
            folder = archive.begin()
            for i in range(3):
                (folder / f"segment-{i:09}.mp4.part").write_bytes(b"test")
            (folder / "segments.csv").write_text("".join(
                f"segment-{i:09}.mp4.part,{2*i},{2*i+2}\n" for i in range(3)
            ))
        progress = []
        def callback(cid, row):
            snap = self.owner.snapshot(cid)
            progress.append((row["sequence"], snap["segments"], snap["bytes"]))
        self.owner.on_segment = callback
        with patch("traffic_api.field_media_archive._probe", return_value=(2.0, False, 0.0)):
            self.owner.recover("cam01")
        self.assertEqual(progress, [(0, 1, 4), (1, 2, 8), (2, 3, 12)])

    def test_callback_failure_does_not_interrupt_publication(self):
        def unavailable(*_):
            raise RuntimeError("queue unavailable")

        recorder = self.recorder(on_segment=unavailable)
        directory = self.root / "cam10"
        directory.mkdir()
        with patch("traffic_api.field_media_archive._probe", return_value=(2.0, False, 0.0)):
            with recorder._archive(recorder._sources["cam10"], directory) as archive:
                folder = archive.begin()
                for i in range(2):
                    (folder / f"segment-{i:09d}.mp4.part").write_bytes(b"data")
                archive.finish("stopped")
        self.assertEqual(recorder.snapshot("cam10")["callback_errors"], 2)
        self.assertEqual(len(list(recorder.iter_segments("cam10"))), 2)

    def test_insufficient_free_space_and_second_owner_never_launch(self):
        recorder = self.recorder(min_free_bytes=2**60)
        with patch("traffic_api.field_recorder.subprocess.Popen") as start:
            recorder.start("cam01")
            wait_for(lambda: recorder.snapshot("cam01")["state"] == "storage_full")
            with _lock(self.root / "cam01"), self.assertRaises(ValueError):
                self.owner.recover("cam01")
            start.assert_not_called()

    def test_twenty_two_isolated_owners_stop_and_restart(self):
        self.stub(self.owner, 'import sys;print("frame=1",flush=True);sys.stdin.readline()')
        cams = [f"cam{i:02d}" for i in range(1, 23)]
        for cid in cams:
            self.owner.start(cid)
        wait_for(lambda: all(self.owner.snapshot(cid)["state"] == "recording" for cid in cams))
        epochs = [self.owner.snapshot(cid)["epoch"] for cid in cams]
        self.assertEqual(len(set(epochs)), 22)
        self.assertEqual(self.owner.start("cam01")["epoch"], epochs[0])
        self.assertEqual(self.owner.stop("cam01")["state"], "stopped")
        for cid in cams[1:]:
            self.assertEqual(self.owner.snapshot(cid)["state"], "recording")
        self.owner.start("cam01")
        wait_for(lambda: self.owner.snapshot("cam01")["state"] == "recording")
        self.assertNotEqual(self.owner.snapshot("cam01")["epoch"], epochs[0])
        self.owner.close()
        self.assertTrue(all(self.owner.snapshot(cid)["state"] == "stopped" for cid in cams))

    def test_only_full_decode_receives_longer_bounded_timeout(self):
        path = self.root / "test.mp4"
        with patch("traffic_api.field_media_archive.inspect_h264",
                   return_value=({}, .08, [0, .04], False)) as inspect:
            _probe("ffprobe", path, capture_sequence=0)
            inspect.assert_called_once_with("ffprobe", path, decode=True, timeout=30)
            inspect.reset_mock()
            _probe("ffprobe", path)
            inspect.assert_called_once_with("ffprobe", path, decode=False, timeout=10)

    def test_blocked_validation_cannot_extend_recording_past_deadline(self):
        marker = self.root / "child-stopped"
        self.stub(self.owner, 'import sys,pathlib;print("frame=1",flush=True);'
                  f'assert sys.stdin.read(1)=="q";pathlib.Path({str(marker)!r}).touch()')
        entered, release = Event(), Event()
        def stalled(*args, **kwargs):
            entered.set()
            release.wait(10)
        with patch.object(Archive, "collect", stalled):
            try:
                self.owner.start("cam01", deadline=time.monotonic() + 2)
                self.assertTrue(entered.wait(1.8))
                wait_for(marker.exists, timeout=4)
                self.assertFalse(release.is_set())
            finally:
                release.set()
                self.owner.stop("cam01")

    def test_supervisor_deadline_stops_even_without_a_control_heartbeat(self):
        self.stub(self.owner, 'import sys;print("frame=1",flush=True);sys.stdin.readline()')
        self.owner.start("cam01", shift_id="first", deadline=time.monotonic() + 1.5)
        wait_for(lambda: self.owner.snapshot("cam01")["state"] == "recording")
        wait_for(lambda: self.owner.snapshot("cam01")["state"] == "stopped", timeout=5)
        self.assertFalse(self.owner.snapshot("cam01")["desired_running"])
        self.assertEqual(self.owner.snapshot("cam01")["gaps"], 0)
        old = self.owner.snapshot("cam01")["epoch"]
        self.owner.start("cam01", shift_id="second", deadline=time.monotonic() + 8)
        wait_for(lambda: self.owner.snapshot("cam01")["state"] == "recording")
        self.assertNotEqual(self.owner.snapshot("cam01")["epoch"], old)

    def test_timeout_and_disconnect_generate_new_epochs(self):
        for i, command in enumerate(("import sys;sys.stdin.readline()", "raise SystemExit(1)"), 1):
            recorder = self.recorder(timeout_seconds=1)
            self.stub(recorder, command)
            camera = f"cam0{i}"
            recorder.start(camera)
            wait_for(lambda: recorder.snapshot(camera)["epoch"] is not None)
            first = recorder.snapshot(camera)["epoch"]
            wait_for(lambda: recorder.snapshot(camera)["epoch"] != first)
            state = recorder.stop(camera)
            self.assertGreaterEqual(state["restarts"], 1)
            self.assertGreaterEqual(state["gaps"], 1)

    def test_first_idr_offset_and_single_tick_only_at_start(self):
        def probe(times, seq):
            document = dict(
                streams=[
                    dict(
                        codec_type="video",
                        codec_name="h264",
                        width=640,
                        height=360,
                        duration="0.08",
                        nb_frames=str(len(times)),
                        nb_read_frames=str(len(times)),
                    )
                ],
                packets=[dict(pts_time=str(t), flags="K_") for t in times],
            )
            with patch(
                "traffic_api.field_media_archive.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, json.dumps(document).encode(), b""),
            ):
                return _probe("ffprobe", self.root / "file", capture_sequence=seq)

        self.assertEqual(probe([0, 0.000011, 0.04], 0), (0.08, False, 0.0))
        self.assertEqual(probe([0, 0.000011, 0.04], 1), (0.08, True, 0.0))
        self.assertEqual(probe([0, 0.000011, 0.000022], 0), (0.08, True, 0.0))
        self.assertEqual(probe([0.28, 0.32], 0), (0.08, False, 0.28))
        self.assertEqual(probe([0, 0, 0.04], 0), (0.08, True, 0.0))
        self.assertTrue(probe([0, 1.5], 0)[1])

    def test_probe_marks_collapsed_rtsp_timestamps(self):
        document = dict(
            streams=[
                dict(
                    codec_type="video",
                    codec_name="h264",
                    width=640,
                    height=360,
                    duration="0.08",
                    nb_frames="3",
                )
            ],
            packets=[dict(pts_time=t, flags="K_") for t in ("0", "0.04", "0.040011")],
        )
        with patch(
            "traffic_api.field_media_archive.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(document).encode(), b""),
        ):
            self.assertEqual(_probe("ffprobe", self.root / "file"), (0.08, True))

    def test_probe_rejects_corrupt_incomplete_and_wrong_codec(self):
        for codec, flags, nb_frames in [("hevc", "K_", "1"), ("h264", "__", "1"), ("h264", "K_", "2")]:
            document = dict(
                streams=[
                    dict(
                        codec_name=codec,
                        codec_type="video",
                        height=64,
                        width=96,
                        duration="1",
                        nb_frames=nb_frames,
                    )
                ],
                packets=[dict(pts_time="0", flags=flags)],
            )
            with patch(
                "traffic_api.field_media_archive.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, json.dumps(document).encode(), b""),
            ):
                with self.assertRaises(ValueError):
                    _probe("ffprobe", self.root / "file")

    def test_capture_validates_picture_count_packet_flags_and_concealed_errors(self):
        for count, flags, stderr in [
            ("0", "K_", b""),
            ("1", "K_C", b""),
            ("1", "K_", b"error while decoding MB 46 51"),
            ("N/A", "K_", b""),
        ]:
            document = dict(
                streams=[dict(codec_name="h264", codec_type="video", width=160, height=96,
                              duration="0.04", nb_frames="1", nb_read_frames=count)],
                packets=[dict(pts_time="0", flags=flags)],
            )
            with self.subTest(count=count, flags=flags, stderr=stderr), patch(
                "traffic_api.field_media_archive.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, json.dumps(document).encode(), stderr),
            ) as probe:
                with self.assertRaisesRegex(ValueError, "picture validation"):
                    _probe("ffprobe", self.root / "file", capture_sequence=2)
                args = probe.call_args.args[0]
                self.assertIn("-count_frames", args)
                self.assertEqual(args[args.index("-threads") + 1], "1")

    @unittest.skipUnless(tool("ffmpeg") and tool("ffprobe"), "Local ffmpeg required")
    def test_damaged_picture_is_retained_without_stopping_following_clips(self):
        original = self.root / "source.mp4"
        subprocess.run(
            [tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=10",
             "-t", "2", "-c:v", "libx264", "-threads", "1", "-g", "10", "-bf", "0", str(original)],
            check=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        packets = json.loads(subprocess.check_output(
            [tool("ffprobe"), "-v", "error", "-show_entries", "packet=pos,size", "-of", "json", str(original)],
            timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ))["packets"]
        # Keep the MP4 index, packet size and initial keyframe intact. Damage
        # a non-key picture late in the second GOP, after stream discovery.
        data = original.read_bytes()
        pos, size = int(packets[16]["pos"]), int(packets[16]["size"])
        cut = pos + size // 4
        bad = data[:cut] + bytes(pos + size - cut) + data[pos + size:]
        directory = self.root / "cam03"
        directory.mkdir()
        with Archive(directory, tool("ffprobe"), self.seen.append) as archive:
            folder = archive.begin()
            for seq, content in enumerate((data, bad, data)):
                path = folder / f"segment-{seq:09d}.mp4.part"
                path.write_bytes(content)
                with (folder / "segments.csv").open("a") as index:
                    index.write(f"{path.name},{2 * seq},{2 * seq + 2}\n")
                archive.collect()
            self.assertEqual([s["sequence"] for s in self.seen], [0, 2])
            self.assertEqual(archive.gaps, 1)
            archive.finish("stopped")
        self.assertEqual((folder / "segment-000000001.mp4.part").read_bytes(), bad)
        self.assertFalse((folder / "segment-000000001.mp4").exists())
        self.assertEqual(list(self.owner.iter_segments("cam03")), self.seen)
        self.assertEqual([(r["sequence"],r["reason"]) for r in iter_gaps(directory)],
                         [(1, "h264_decode_error")])

    @unittest.skipUnless(tool("ffmpeg") and tool("ffprobe"), "Local ffmpeg required")
    def test_synthetic_cpu_packet_copy_including_b_frame_timing(self):
        source = self.root / "synthetic.mp4"
        subprocess.run(
            [
                tool("ffmpeg"),
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x96:rate=10",
                "-t",
                "5.1",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-g",
                "10",
                "-bf",
                "2",
                str(source),
            ],
            check=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        recorder = self.recorder(ffmpeg=tool("ffmpeg"), ffprobe=tool("ffprobe"), segment_seconds=2)
        args = recorder._command("cam01")
        args = args[: args.index("-rtsp_transport")] + ["-i", str(source)] + args[args.index("-map") :]
        directory = self.root / "cam01"
        directory.mkdir()
        with Archive(directory, tool("ffprobe"), self.seen.append) as archive:
            folder = archive.begin()
            subprocess.run(
                args,
                cwd=folder,
                check=True,
                timeout=15,
                stdout=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            archive.collect()
            archive.finish("stopped")
            self.assertEqual(archive.gaps, 0)
        segments = list(recorder.iter_segments("cam01"))
        self.assertEqual(self.seen, segments)
        self.assertEqual([s["duration_seconds"] for s in segments], [2.0, 2.0, 1.1])
        times = [datetime.fromisoformat(s["started_at"]) for s in segments]
        self.assertEqual([(t - times[0]).total_seconds() for t in times], [0.0, 2.0, 4.0])
