"""Retained recording admission under deterministic concurrent reads and changes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from email.utils import formatdate
import hashlib
import os
from pathlib import Path
from threading import Event
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from study_tools.contracts import canonical
from test_review_studio_media import CAMERA, RUN, SESSION, RetainedFixture, save
from traffic_api.prototype_run_api import create_prototype_run_router
from traffic_api.prototype_run_controller import PrototypeRunError


class ObservedFile:
    def __init__(self, stream, first_read):
        self.stream = stream
        self.first_read = first_read
        self.bytes_read = 0

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def read(self, size):
        if self.first_read is not None:
            callback, self.first_read = self.first_read, None
            callback()
        chunk = self.stream.read(size)
        self.bytes_read += len(chunk)
        return chunk


class LargeRecordingPlaybackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='recording-playback-inert-')
        self.addCleanup(temporary.cleanup)
        self.fixture = RetainedFixture(Path(temporary.name))
        self.controller = self.fixture.controller
        self.data = bytes(range(251)) * 9000
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.fixture.path.write_bytes(self.data)
        self.fixture.manifest['input_sha256'] = self.sha
        self.fixture.status.update(input_sha256=self.sha,
            run_manifest_sha256=save(self.fixture.directory/'manifest.json', self.fixture.manifest),
            source_epoch='synthetic-playback', first_pts=0, time_base_num=1, time_base_den=30,
            observed_start='2026-11-17T08:00:00Z', observed_end='2026-11-17T08:00:01Z',
            processed_frames=31, accepted_frames=31, rejected_frames=0, persisted_passages=0,
            persisted_turns=0, test_only=True, field_accepted=False)
        index = canonical({'version': 1, 'run_id': RUN, 'camera_id': CAMERA, 'session_id': SESSION,
                           'candidates': {}, 'images': {}, 'capped': False})
        (self.fixture.directory/'review-evidence-index.json').write_bytes(index)
        self.fixture.status['review_evidence_index_sha256'] = hashlib.sha256(index).hexdigest()
        self.fixture.retention.update(input_sha256=self.sha, bytes=len(self.data))
        self.fixture.status['retention'].update(sha256=self.sha, bytes=len(self.data))
        self.fixture.write_retention()

    @contextmanager
    def observe_open(self, first_read=None):
        streams = []
        original_open = Path.open

        def observed_open(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            if path != self.fixture.path:
                return stream
            observed = ObservedFile(stream, first_read)
            streams.append(observed)
            self.addCleanup(stream.close)
            return observed

        with patch.object(Path, 'open', observed_open):
            yield streams

    @contextmanager
    def paused_hash(self):
        entered, release = Event(), Event()

        def first_read():
            entered.set()
            if not release.wait(10):
                raise AssertionError('Test did not release the retained-file scan')

        with self.observe_open(first_read) as streams, ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(self.controller.open_recording, RUN)
            try:
                self.assertTrue(entered.wait(5), 'The handle never entered its file scan')
                yield future, release, pool, streams
            finally:
                release.set()

    def test_review_queue_status_and_report_binding_can_finish_during_the_recording_hash(self):
        database = SimpleNamespace(
            get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name='sqlite')),
            scalars=lambda statement: SimpleNamespace(all=lambda: []), rollback=lambda: None)
        self.controller._sessions = lambda: nullcontext(database)
        with self.paused_hash() as (future, release, pool, streams):
            status = pool.submit(self.controller.get_run, RUN).result(timeout=5)
            self.assertEqual((status['run_id'], status['session_id']), (RUN, SESSION))
            page = pool.submit(self.controller.tracks, RUN).result(timeout=5)
            self.assertEqual(page, {'run_id': RUN, 'session_id': SESSION, 'items': [], 'next_cursor': None})
            binding = pool.submit(self.controller.resolve_run, RUN, status['run_manifest_sha256']).result(timeout=5)
            status_sha = hashlib.sha256((self.fixture.directory/'status.json').read_bytes()).hexdigest()
            self.assertEqual(binding['final_status_sha256'], status_sha)
            self.assertEqual(binding['accepted_frames'], 31)
            self.assertFalse(future.done(), 'The paused read must still be in progress')
            release.set()
            owned = future.result(timeout=5)
            try:
                self.assertEqual(len(streams), 1)
                self.assertIs(owned.stream, streams[0])
                self.assertEqual((owned.size, owned.sha256, owned.stream.bytes_read),
                                 (len(self.data), self.sha, len(self.data)))
                self.assertEqual(owned.stream.tell(), 0)
            finally:
                owned.stream.close()

    def assert_conflict_and_closed(self, future, streams):
        with self.assertRaises(PrototypeRunError) as caught:
            future.result(timeout=5)
        self.assertEqual((caught.exception.status_code, caught.exception.code),
                         (409, 'recording_integrity_conflict'))
        self.assertEqual(len(streams), 1)
        self.assertTrue(streams[0].closed)

    def test_terminal_status_generation_change_during_hash_rejects_the_open_handle(self):
        with self.paused_hash() as (future, release, _, streams):
            self.fixture.status['state'] = 'stopped'
            self.fixture.write_status()
            self.assertEqual(self.controller._studio_run(RUN)[1]['state'], 'stopped')
            release.set()
            self.assert_conflict_and_closed(future, streams)

    def test_terminal_status_can_publish_ancillary_metadata_during_hash(self):
        with self.paused_hash() as (future, release, pool, streams):
            pool.submit(self.controller._update, RUN, analysis_slot_state='released',
                        review_evidence_limits={'retained_targets': 0}).result(timeout=5)
            release.set()
            owned = future.result(timeout=5)
            try:
                self.assertEqual(len(streams), 1)
                self.assertIs(owned.stream, streams[0])
                self.assertEqual((owned.sha256, owned.stream.tell()), (self.sha, 0))
            finally:
                owned.stream.close()

    def test_recording_path_replacement_during_hash_rejects_original_open_handle(self):
        path = self.fixture.path
        replacement = path.with_name('replacement.mp4')
        replacement.write_bytes(self.data)
        original_lstat = Path.lstat
        replaced = Event()
        replacement_stat = original_lstat(replacement)
        self.assertNotEqual((replacement_stat.st_dev, replacement_stat.st_ino),
                            (path.lstat().st_dev, path.lstat().st_ino))

        # Windows normally keeps an opened Python file non-delete-sharing. Use
        # the metadata of a real second file to model the post-scan pathname.
        def path_stat(candidate, *args, **kwargs):
            if candidate == path and replaced.is_set():
                return replacement_stat
            return original_lstat(candidate, *args, **kwargs)

        with patch.object(Path, 'lstat', path_stat), self.paused_hash() as (future, release, _, streams):
            replaced.set()
            release.set()
            self.assert_conflict_and_closed(future, streams)

    def test_range_response_serves_the_verified_handle_once_and_closes_it(self):
        app = FastAPI()
        app.include_router(create_prototype_run_router(
            controller=self.controller, require_read=lambda: None, require_control=lambda: None))
        start, end = 1048572, 1048580
        with self.observe_open() as streams, TestClient(app) as client:
            response = client.get(f'/api/prototype/runs/{RUN}/recording',
                headers={'Range': f'bytes={start}-{end}', 'If-Range': f'"{self.sha}"'})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, self.data[start:end + 1])
        self.assertEqual(response.headers['content-range'], f'bytes {start}-{end}/{len(self.data)}')
        self.assertEqual(response.headers['content-length'], str(end - start + 1))
        self.assertEqual(response.headers['etag'], f'"{self.sha}"')
        self.assertEqual(response.headers['last-modified'], formatdate(self.fixture.path.stat().st_mtime, usegmt=True))
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0].bytes_read, len(self.data) + end - start + 1)
        self.assertTrue(streams[0].closed)

    def test_warm_range_reads_reuse_only_the_unchanged_handle_fingerprint(self):
        with self.observe_open() as streams:
            cold = self.controller.open_recording(RUN)
            cold.stream.close()
            self.assertIsNotNone(self.controller._recording_verified_tag)
            warm = self.controller.open_recording(RUN)
            try:
                self.assertEqual(warm.stream.tell(), 0)
                self.assertEqual([stream.bytes_read for stream in streams], [len(self.data), 0])
            finally:
                warm.stream.close()

        first_stat = self.fixture.path.stat()
        self.fixture.path.write_bytes(b'x' + self.data[1:])
        os.utime(self.fixture.path, ns=(first_stat.st_atime_ns, first_stat.st_mtime_ns))
        self.assertEqual(self.fixture.path.stat().st_mtime_ns, first_stat.st_mtime_ns)
        with self.observe_open() as streams:
            with self.assertRaises(PrototypeRunError) as caught:
                self.controller.open_recording(RUN)
            self.assertEqual(caught.exception.code, 'recording_integrity_conflict')
            self.assertEqual(streams[0].bytes_read, len(self.data))
            self.assertTrue(streams[0].closed)

    def test_unavailable_change_time_rechecks_bytes_on_each_open(self):
        with (self.observe_open() as streams, patch(
                'traffic_api.prototype_run_controller._recording_change_time', return_value=None)):
            for _ in range(2):
                self.controller.open_recording(RUN).stream.close()
            self.assertEqual([stream.bytes_read for stream in streams], [len(self.data)] * 2)
            self.assertIsNone(self.controller._recording_verified_tag)

    def test_simultaneous_opens_verify_the_same_unchanged_file_once(self):
        with self.paused_hash() as (first, release, pool, streams):
            second = pool.submit(self.controller.open_recording, RUN)
            release.set()
            for pending in (first, second):
                pending.result(timeout=5).stream.close()
            self.assertEqual([stream.bytes_read for stream in streams], [len(self.data), 0])
