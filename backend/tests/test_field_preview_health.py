"""Preview regression checks use generated pictures only, with no RTSP connection."""

from io import BytesIO
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from traffic_api.field_preview import Preview, _publish, fresh_at, read_frame
from traffic_api.field_service import ROOT, Streams
from traffic_api.field_store import FieldConfig


FFMPEG = ROOT / ".toolchain/ffmpeg/bin/ffmpeg.exe"
JPEG = b"\xff\xd8picture\xff\xd9"


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        config = FieldConfig(cameras=[dict(
            camera_id="cam01", name="Fixture", main="rtsp://192.168.1.5/m", sub="rtsp://192.168.1.5/s",
        )])
        self.spec = config.cameras[0]
        self.streams = Streams(self.home, config, str(FFMPEG))
        self.addCleanup(self.streams.close)
        self.target = self.home / "preview/cam01.jpg"

    def test_preview_rejects_stale_future_and_incomplete_jpegs(self):
        _publish(self.target, JPEG)
        self.assertTrue(fresh_at(self.target))
        self.assertEqual(read_frame(self.target), JPEG)
        for delta in (-6, 30):
            stamp = time.time() + delta
            os.utime(self.target, (stamp, stamp))
            self.assertIsNone(fresh_at(self.target))
            self.assertIsNone(read_frame(self.target))
        self.target.write_bytes(JPEG[:-1])
        self.assertIsNone(fresh_at(self.target))
        self.assertIsNone(read_frame(self.target))

    def test_delayed_disk_write_is_not_published_with_fresh_timestamp(self):
        with patch("traffic_api.field_preview.time.time", side_effect=[100.0, 105.0]):
            self.assertFalse(_publish(self.target, JPEG))
        self.assertFalse(self.target.exists())

    def test_locked_target_retries_without_refreshing_previous_frame(self):
        _publish(self.target, JPEG)
        stamp = self.target.stat().st_mtime_ns
        replace = os.replace
        attempts = []

        def busy(src, dst):
            attempts.append(src)
            if len(attempts) == 1:
                raise PermissionError()
            self.assertEqual(self.target.stat().st_mtime_ns, stamp)
            replace(src, dst)

        with patch("traffic_api.field_preview.os.replace", side_effect=busy):
            _publish(self.target, JPEG.replace(b"picture", b"next"))
        self.assertEqual(len(attempts), 2)
        self.assertIn(b"next", read_frame(self.target))
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_stalled_process_is_recycled_without_reusing_old_preview(self):
        child = Mock()
        child.process.poll.return_value = None
        with patch("traffic_api.field_preview.Thread") as thread:
            thread.return_value.is_alive.return_value = True
            job = Preview(child, self.target)
        self.assertFalse(job.failed())
        job.updated = time.monotonic() - 6
        self.streams.previews["cam01"] = job
        self.assertFalse(self.streams.preview(self.spec, True))
        child.close.assert_called_once()
        self.assertEqual(self.streams.health("cam01")["preview_restarts"], 1)
        self.assertFalse(self.streams.health("cam01")["preview_running"])

    @unittest.skipUnless(FFMPEG.is_file(), "Local FFmpeg missing")
    def test_ffmpeg_timestamp_jump_does_not_duplicate_frames(self):
        with patch("traffic_api.field_service.Child") as child, patch("traffic_api.field_service.Preview") as preview:
            preview.return_value.updated = None
            self.streams.preview(self.spec, True)
        args = child.call_args.args[0]
        output_args = args[args.index("-an"):]
        # Three pictures a second apart followed by a jump in source timestamps.
        output_args[2] = r"setpts=PTS+8/TB*gte(N\,2)," + output_args[2]
        result = subprocess.run(
            [str(FFMPEG), "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "lavfi",
             "-i", "testsrc2=size=640x360:rate=1:duration=3", *output_args],
            timeout=10, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout.count(b"\xff\xd9"), 3)
        process = SimpleNamespace(stdout=BytesIO(result.stdout))
        job = Preview(SimpleNamespace(process=process), self.target)
        self.addCleanup(job.thread.join)
        job.thread.join(3)
        self.assertFalse(job.thread.is_alive())
        self.assertEqual(job.errors, 0)
        self.assertTrue(result.stdout.endswith(read_frame(self.target)))
