"""Isolated import state transitions. No network, real media worker or shared storage."""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from starlette.requests import ClientDisconnect

from traffic_api import recording_import as ingest


# This is only the container signature consumed before the fake probe runs.
BODY = b'\x00\x00\x00\x14ftypisom' + b'synthetic payload'
STREAM = dict(codec_name='h264', width=96, height=64, start_pts=-150, time_base='2/180000')
MAX_SAFE = 2**53 - 1


class Chunks:
    def __init__(self, *items):
        self.items = items
        self.started = False

    async def stream(self):
        self.started = True
        for item in self.items:
            if isinstance(item, Exception):
                raise item
            if isinstance(item, asyncio.Event):
                await item.wait()
            else:
                yield item


class ImportEdges(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.temp / 'imports'
        self.store = self.reopen()
        self.probe = self.enterContext(patch.object(ingest.subprocess, 'run'))
        self.metadata()

    def reopen(self):
        return ingest.RecordingImportStore(self.root, self.temp / 'fake-ffprobe', max_bytes=len(BODY))

    def metadata(self, *, duration='0.375', **stream):
        data = {'streams': [STREAM | stream], 'format': {'duration': duration}}
        self.probe.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(data).encode())

    async def upload(self, request=None, *, length=None):
        return await self.store.upload(request or Chunks(BODY), label='Test clip.mp4', length=length)

    async def reject(self, status, code, request=None, *, length=None):
        with self.assertRaises(ingest.RecordingImportError) as caught:
            await self.upload(request, length=length)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))
        self.assertFalse(self.store.list_inputs())
        self.assertFalse(list(self.root.glob('*')))

    async def retry(self):
        self.probe.side_effect = None
        self.metadata()
        item = await self.upload(length=len(BODY))
        self.assertEqual(self.reopen().list_inputs(), (item,))
        self.assertEqual(item.path.read_bytes(), BODY)
        self.assertEqual(item.input_sha256, sha256(BODY).hexdigest())
        self.assertEqual(list(self.root.iterdir()), [item.path.parent])
        return item

    async def test_exact_limit_chunked_upload_unknown_length_and_negative_timestamp(self):
        self.metadata(duration='N/A', codec_name='av1', side_data_list=[dict(rotation=0)])
        item = await self.upload(Chunks(b'', BODY[:4], b'', BODY[4:10], BODY[10:]))
        self.assertEqual(item.size_bytes, len(BODY))
        self.assertIsNone(item.duration_seconds)
        self.assertEqual((item.media_zero_pts, item.time_base_num, item.time_base_den), (-150, 1, 90_000))
        self.assertEqual(item.path.read_bytes(), BODY)
        self.assertEqual(item.timeline_binding(), self.reopen().get(item.input_id).timeline_binding())

    async def test_declared_over_limit_is_rejected_without_consuming_a_byte(self):
        source = Chunks(BODY)
        await self.reject(413, 'recording_too_large', source, length=len(BODY)+1)
        self.assertFalse(source.started)
        self.assertFalse(self.root.exists())
        self.probe.assert_not_called()

    async def test_worker_never_receives_overflow_or_length_mismatch(self):
        await self.reject(413, 'recording_too_large', Chunks(BODY, b'!'), length=1)
        for request, length in ((Chunks(BODY), len(BODY)-1), (Chunks(BODY[:-1]), len(BODY)), (Chunks(b''), None)):
            with self.subTest(declared_length=length):
                await self.reject(422, 'incomplete_recording_upload', request, length=length)
        self.probe.assert_not_called()
        await self.retry()

    async def test_midstream_client_disconnect_is_recoverable(self):
        await self.reject(408, 'recording_upload_interrupted', Chunks(BODY[:8], ClientDisconnect()))
        self.probe.assert_not_called()
        await self.retry()

    async def test_body_timeout_releases_slot(self):
        with patch.object(ingest, 'RECORDING_UPLOAD_TIMEOUT_SECONDS', 0):
            await asyncio.wait_for(self.reject(408, 'recording_upload_interrupted', Chunks(asyncio.Event())), 2)
        await self.retry()

    async def test_pending_probe_rejects_competing_upload_and_hides_partial_input(self):
        probing, release = asyncio.Event(), asyncio.Event()
        pool = ingest.run_in_threadpool

        async def pause_probe(fn, *args):
            if fn == self.store._probe:
                probing.set()
                await release.wait()
            return await pool(fn, *args)

        with patch.object(ingest, 'run_in_threadpool', pause_probe):
            active = asyncio.create_task(self.upload())
            try:
                await asyncio.wait_for(probing.wait(), 3)
                self.assertFalse(self.reopen().list_inputs())
                other = Chunks(BODY)
                with self.assertRaises(ingest.RecordingImportError) as busy:
                    await self.upload(other)
                self.assertEqual((busy.exception.status, busy.exception.code), (409, 'recording_import_busy'))
                self.assertFalse(other.started)
            finally:
                release.set()
                item = await asyncio.wait_for(active, 3)
        self.assertEqual(self.reopen().list_inputs(), (item,))
        self.probe.assert_called_once()

    async def test_explicit_cancellation_after_partial_body_never_publishes(self):
        paused = asyncio.Event()
        class PausedBody:
            async def stream(self):
                yield BODY[:16]
                paused.set()
                await asyncio.Event().wait()
        task = asyncio.create_task(self.upload(PausedBody()))
        try:
            await asyncio.wait_for(paused.wait(), 3)
            self.assertEqual(len(list(self.root.glob('.staging-*'))), 1)
            self.assertFalse(self.store.list_inputs())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.probe.assert_not_called()
        await self.retry()

    async def test_storage_failure_during_final_manifest_sync_then_retry(self):
        with patch.object(ingest.os, 'fsync', side_effect=[None, OSError('synthetic disk full')]):
            await self.reject(503, 'recording_store_unavailable')
        self.probe.assert_called_once()
        await self.retry()

    async def test_short_write_prevents_probe(self):
        async def short_write(fn, block):
            self.assertEqual(fn.__name__, 'write')
            return len(block)-1
        with patch.object(ingest, 'run_in_threadpool', short_write):
            await self.reject(503, 'recording_store_unavailable')
        self.probe.assert_not_called()
        await self.retry()

    async def test_restart_ignores_orphan_staging_without_deleting_unknown_content(self):
        orphan = self.root / ('.staging-import-' + '1'*32)
        orphan.mkdir(parents=True)
        (orphan/'source.mp4').write_bytes(BODY)
        self.assertFalse(self.reopen().list_inputs())
        item = await self.upload()
        self.assertEqual(self.reopen().list_inputs(), (item,))
        self.assertEqual((orphan/'source.mp4').read_bytes(), BODY)

    async def test_failed_next_probe_preserves_previous_success_on_restart(self):
        prior = await self.upload()
        self.probe.side_effect = subprocess.TimeoutExpired('fake-ffprobe', 20)
        with self.assertRaises(ingest.RecordingImportError) as caught:
            await self.upload()
        self.assertEqual(caught.exception.code, 'recording_probe_timed_out')
        self.assertEqual(self.reopen().list_inputs(), (prior,))
        self.assertEqual(list(self.root.iterdir()), [prior.path.parent])

    async def test_unavailable_probe_and_invalid_response_clear_staging(self):
        self.probe.side_effect = OSError('simulated unavailable executable')
        await self.reject(503, 'recording_probe_unavailable')
        self.probe.side_effect = None
        for result, code in (
            (SimpleNamespace(returncode=1, stdout=b''), 'invalid_mp4_recording'),
            (SimpleNamespace(returncode=0, stdout=b' ' * 8193), 'invalid_mp4_recording'),
            (SimpleNamespace(returncode=0, stdout=b'{"streams": [null]}'), 'recording_timeline_unavailable'),
            (SimpleNamespace(returncode=0, stdout=b'{"streams": []}'), 'recording_timeline_unavailable'),
            (SimpleNamespace(returncode=0, stdout=b'{'), 'recording_timeline_unavailable'),
        ):
            with self.subTest(code=code, response_size=len(result.stdout)):
                self.probe.return_value = result
                await self.reject(422, code)
        await self.retry()

    async def test_invalid_rotation_or_codec_does_not_pollute_catalog(self):
        self.metadata(codec_name='hevc')
        await self.reject(422, 'unsupported_recording_codec')
        for degrees in (-90, 90, 180):
            with self.subTest(degrees=degrees):
                self.metadata(side_data_list=[{}, dict(rotation=degrees)])
                await self.reject(422, 'unsupported_recording_rotation')
        await self.retry()

    async def test_time_base_dimension_and_browser_integer_limits(self):
        cases = [
            dict(time_base='1/0'), dict(time_base='-1/90000'), dict(time_base='0/1'),
            dict(start_pts=MAX_SAFE+1), dict(start_pts=-MAX_SAFE-1), dict(start_pts=True),
            dict(width=4096, height=2731), dict(width=False), dict(height=0),
            dict(duration='NaN'), dict(duration='Infinity'), dict(duration='-0.1'),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.metadata(**case)
                await self.reject(422, 'recording_timeline_unavailable')
        self.metadata(start_pts=-MAX_SAFE, time_base=f'1/{MAX_SAFE}')
        item = await self.upload()
        self.assertEqual(self.reopen().get(item.input_id).media_zero_pts, -MAX_SAFE)

    async def test_restart_drops_only_the_item_with_a_corrupt_manifest(self):
        first = await self.upload()
        second = await self.upload()
        self.assertNotEqual(first.input_id, second.input_id)
        manifest = first.path.with_name('manifest.json')
        original = json.loads(manifest.read_bytes())
        for mutation in (dict(input_id=second.input_id), dict(created_at='2026-01-01T00:00:00'),
                         dict(metadata_sha256='0'*64), dict(size_bytes=len(BODY)-1)):
            with self.subTest(mutation=mutation):
                manifest.write_text(json.dumps(original | mutation), encoding='utf-8')
                restarted = self.reopen()
                self.assertEqual(restarted.list_inputs(), (second,))
                self.assertEqual(restarted.find_by_sha256(second.input_sha256), second)
