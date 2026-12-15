"""Isolated checks against the same sealed native recording fixture as Studio."""
import base64
import gzip
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_recording_measurements import Fixture, RUN
from traffic_api.recording_evidence import extract


class RecordingEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        studio = self.root / 'data/studio'
        run = studio / 'runs' / RUN
        run.parent.mkdir(parents=True)
        fixture = Fixture(self.root, [.2, .3, .7, .8])
        fixture.directory.rename(run)
        fixture.directory = run
        fixture.cache = studio / 'data/recording-reports' / RUN / 'trajectory-cache'
        self.jpeg = b'\xff\xd8synthetic test bytes\xff\xd9'
        for row in fixture.rows[1:]:
            row['image_jpeg_base64'] = base64.b64encode(self.jpeg).decode()
        fixture.write_log()
        fixture.measure()
        self.worker = run / 'worker.ndjson'
        self.archive_root = self.root / 'output/vision/review-evidence'

    def test_original_artifacts_preserved_and_exact_bytes_recovered(self):
        original = self.worker.read_bytes()
        package = extract(self.root, RUN, frames=[4, 1], archive=True)
        self.assertEqual(self.worker.read_bytes(), original)
        self.assertEqual(gzip.decompress((package/'worker.ndjson.gz').read_bytes()), original)
        receipt = json.loads((package/'manifest.json').read_bytes())
        self.assertEqual(receipt['archive']['restored_sha256'], hashlib.sha256(original).hexdigest())
        self.assertEqual([x['frame']['frame_id'] for x in receipt['extracted_frames']], [1,4])
        for row in receipt['extracted_frames']:
            self.assertEqual((package/row['name']).read_bytes(), self.jpeg)
            self.assertNotIn('image_jpeg_base64', row['frame'])
        other = extract(self.root, RUN, frames=[1])
        self.assertNotEqual(package, other)
        self.assertFalse((other/'worker.ndjson.gz').exists())

    def test_bad_selection_and_modified_log_produce_no_package(self):
        for frames in ([0], [5], [True], [], [1,1]):
            with self.assertRaises(ValueError):
                extract(self.root, RUN, frames=frames)
        with self.assertRaises(ValueError):
            extract(self.root, '../run', archive=True)
        self.worker.write_bytes(self.worker.read_bytes() + b'changed')
        with self.assertRaises(ValueError):
            extract(self.root, RUN, archive=True)
        self.assertFalse(self.archive_root.exists())

    def test_archive_failure_publishes_nothing(self):
        with patch('traffic_api.recording_evidence.gzip.open', side_effect=OSError):
            with self.assertRaises(OSError):
                extract(self.root, RUN, frames=[1], archive=True)
        self.assertFalse(list(self.archive_root.iterdir()))
