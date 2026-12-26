"""Local extractor tests. Use the real media, geometry and JPEG codecs without a GPU."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from runpy import run_path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import av
import numpy as np
from PIL import Image

from vision.field_geometry import FrameGeometry


with patch("sys.path", list(sys.path)):
    script = run_path(str(Path(__file__).resolve().parents[1] / "scripts/itc-video-tracks.py"))


class VideoTracksTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.out = self.home / "tracks-output"
        self.media = self.home / "fixture.mp4"
        self.args = ["--video", str(self.media), "--source-id", "test", "--output", str(self.out)]

    def test_custom_input_and_line_validation(self):
        options = script["parse_args"](self.args + ["--line", "0.5", "0.1", "0.5", "0.9"])
        self.assertEqual(options.line, [.5, .1, .5, .9])
        for bad in (["--line", "0", "0", "1.01", "0"], ["--line", "0", "0", "nan", "1"],
                    ["--line", "0.5", "0.5", "0.5", "0.5"], ["--source-id", "../out"],
                    ["--output", str(self.home)], ["--camera", "road"], ["--source-id", "CON"]):
            with self.assertRaises(SystemExit), redirect_stderr(StringIO()):
                script["parse_args"](self.args + bad)

    def test_views_keep_best_distinct_times_and_short_tracks_without_duplication(self):
        views = [dict(frame=i, elapsed_us=i*40_000, quality=100 if 8 <= i <= 36 else 1)
                 for i in range(60)]
        chosen = script["select_views"](views)
        self.assertTrue(3 <= len(chosen) <= 5)
        self.assertTrue(all(v["quality"] == 100 for v in chosen))
        self.assertTrue(all(b["frame"] > a["frame"] for a, b in zip(chosen, chosen[1:])))
        self.assertEqual(script["select_views"](views[:1]), views[:1])

    def test_side_preference_requires_visible_vehicle(self):
        geo = FrameGeometry(1)
        geo.append(0, [(1, (.05, .1, .35, .2)), (2, (.6, .4, 1, .5))])
        geo.append(80_000, [(1, (.05, .1, .35, .2)), (2, (.1, .11, .34, .21))])
        args = (geo.export()["frame_geometry"], 1000, 1000)
        standard, wide = (script["observed"](*args, mode) for mode in (False, True))
        self.assertGreater(wide[1][0]["quality"], standard[1][0]["quality"])
        self.assertEqual(wide[2][0]["quality"], standard[2][0]["quality"])
        self.assertEqual(wide[1][1]["quality"], standard[1][1]["quality"])
        self.assertEqual(wide[2][0]["bounds_px"][2], 1000)

    def fixture(self):
        with av.open(str(self.media), "w") as writer:
            stream = writer.add_stream("mpeg4", rate=25)
            stream.width, stream.height = 160, 100
            for i in range(5):
                frame = av.VideoFrame.from_ndarray(np.full((100, 160, 3), 40*i, dtype=np.uint8), format="rgb24")
                for packet in stream.encode(frame):
                    writer.mux(packet)
            for packet in stream.encode():
                writer.mux(packet)
        info = script["describe"](self.media, None)
        geometry = FrameGeometry(1)
        for i in range(5):
            geometry.append(i * 40_000, [(3, (.25, .25, .75, .75))])
        track = dict(track_id=3, label="truck", crossings=2, itc_auto="UNKNOWN", itc_reason="axle_check_needed",
                     native_votes='{"Truck":3}', native_label="Truck", study_class="HV", supporting_views=3)
        result = dict(camera_id="test", epoch=info["sha256"], tracks_detail=[track], tracks=1,
                      crossings=2, frames=5, events=[dict(track_id=3), dict(track_id=3)], **geometry.export())
        return dict(**info, line=script["LINE"], result=result)

    def test_crops_only_roundtrip_checks_pixels_line_and_source(self):
        evidence = self.fixture()
        script["publish"](self.out / "evidence/test.json", evidence)
        args = self.args + ["--crops-only"]
        with self.assertRaisesRegex(ValueError, "identity changed"):
            script["main"](args + ["--line", "0", ".2", "1", ".2"])
        with redirect_stdout(StringIO()):
            script["main"](args)
        rows = json.loads((self.out / "tracks/test.json").read_bytes())
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["id"], row["frames"], row["crossed"], row["crossings"]), ("test-003", 5, True, 2))
        self.assertEqual(row["native_votes"], {"Truck": 3})
        self.assertEqual(json.loads((self.out / "quality/test.json").read_bytes()), {"test-003": []})
        for view in row["views"]:
            filename = self.out / view["path"]
            self.assertEqual(script["digest"](filename), view["sha256"])
            self.assertEqual(view["bounds_px"], [33, 21, 127, 79])
            with Image.open(filename) as image:
                self.assertEqual(image.size, (94, 58))
                self.assertAlmostEqual(image.getpixel((47, 29))[0], (view["frame"] - 1) * 40, delta=8)
        with self.assertRaisesRegex(ValueError, "already exists"):
            script["main"](args)

    def test_source_limit_and_digest_checked_before_inference(self):
        self.fixture()
        with self.assertRaisesRegex(ValueError, "checksum"):
            script["describe"](self.media, "0"*64)
        with patch.dict(script["describe"].__globals__, MAX_SECONDS=.1):
            with self.assertRaisesRegex(ValueError, "uninterrupted"):
                script["describe"](self.media, None)
