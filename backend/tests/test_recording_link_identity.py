"""Windows hard-link metadata must not invalidate a sealed Studio recording."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_recording_measurements import Fixture, RUN
from traffic_api import recording_evidence, recording_measurements as measurements
from traffic_api.recording_report import ObservedRecordingFacts, RecordingReportError


class RecordingLinkIdentityTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.recording = Fixture(self.root, [.3, .3, .7, .7], cuda=True)
        run = self.root / 'runs' / RUN
        run.parent.mkdir()
        self.recording.directory.rename(run)
        self.recording.directory = run
        self.cache = self.root / 'data' / 'recording-reports' / RUN / 'trajectory-cache'
        self.cache.parent.mkdir(parents=True)
        self.receipt = self.cache.parent / 'observed-facts-v1' / 'receipt.json'
        self.video = run / 'retained-input.mp4'
        self.master = self.root / 'media' / 'sha256' / (self.recording.input_sha + '.mp4')
        self.master.parent.mkdir(parents=True)
        os.link(self.video, self.master)
        self.original = self.select()
        self.receipt_bytes = self.receipt.read_bytes()
        self.key = self.original['classification_evidence']['projection_id']
        self.projection = self.cache / (self.key + '.ndjson')
        self.manifest = self.cache / (self.key + '.json')

    def select(self):
        record = self.recording
        return ObservedRecordingFacts().select(
            record.directory, self.cache, record.run, record.tracks, {'start_us': 0, 'end_us': 300_001})

    def add_link(self, *, duplicate=False):
        # NTFS changes ChangeTime on the open handle, but not creation time
        # from the file path. Reproduce this even on POSIX and coarse clocks.
        previous = json.loads(self.manifest.read_bytes())
        fingerprint = previous['fingerprint']
        path_time = fingerprint['video_identity'][4]
        handle_time = fingerprint['video_handle_identity'][4] + 1_000_000
        other = self.root / 'runs' / 'second' / 'retained-input.mp4'
        other.parent.mkdir()
        os.link(self.master, other)
        original_file, original_handle = measurements._file_identity, measurements._handle_signature

        def file_identity(path):
            signature = original_file(path)
            if path in (self.video, self.master):
                signature[4] = path_time
            return signature

        def handle_signature(stream, signature):
            value = original_handle(stream, signature)
            if Path(stream.name) in (self.video, self.master):
                value[4] = handle_time
            return value

        self.enterContext(patch.object(measurements, '_file_identity', file_identity))
        self.enterContext(patch.object(measurements, '_handle_signature', handle_signature))
        self.enterContext(patch.object(recording_evidence, '_file_identity', file_identity))
        if duplicate:
            # Older readers could already have rebuilt the same projection
            # under a different key before rejecting the observed index.
            fingerprint['video_handle_identity'][4] = handle_time
            other_key = measurements._digest(fingerprint)
            self.assertNotEqual(other_key, self.key)
            (self.cache / (other_key + '.json')).write_bytes(measurements._canonical(previous))
            (self.cache / (other_key + '.ndjson')).write_bytes(self.projection.read_bytes())

    def test_reopening_after_another_run_links_the_video_keeps_original_receipt(self):
        self.add_link()
        self.assertEqual(self.select(), self.original)
        self.assertEqual(self.receipt.read_bytes(), self.receipt_bytes)

    def test_existing_duplicate_does_not_displace_sealed_projection(self):
        self.add_link(duplicate=True)
        self.assertEqual(self.select(), self.original)
        self.assertEqual(self.receipt.read_bytes(), self.receipt_bytes)

    def test_evidence_extractor_uses_sealed_projection_despite_duplicate(self):
        self.add_link(duplicate=True)
        *_, source = recording_evidence._binding(self.root, RUN)
        self.assertEqual(source['projection_id'], self.key)
        self.assertEqual(self.receipt.read_bytes(), self.receipt_bytes)

    def test_changed_bytes_under_same_size_and_mtime_are_rejected(self):
        self.add_link()
        before = self.video.stat()
        self.master.write_bytes(b'X' * before.st_size)
        os.utime(self.master, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(measurements._file_identity(self.video),
                         json.loads(self.manifest.read_bytes())['fingerprint']['video_identity'])
        with self.assertRaisesRegex(RecordingReportError, 'observed_facts_unavailable'):
            self.select()
        self.assertEqual(self.receipt.read_bytes(), self.receipt_bytes)

    def test_unrelated_links_cannot_stand_in_for_the_verified_master(self):
        self.add_link()
        self.master.rename(self.root / 'unrelated.mp4')
        self.master.write_bytes(self.video.read_bytes())
        self.assertFalse(self.master.samefile(self.video))
        with self.assertRaisesRegex(RecordingReportError, 'observed_facts_unavailable'):
            self.select()

    def test_duplicate_does_not_repair_modified_original_projection(self):
        self.add_link(duplicate=True)
        self.projection.write_bytes(b'X' * self.projection.stat().st_size)
        with self.assertRaises(measurements.RecordingEvidenceError):
            recording_evidence._binding(self.root, RUN)
