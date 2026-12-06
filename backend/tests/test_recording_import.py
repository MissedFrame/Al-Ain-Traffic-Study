import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from traffic_api.recording_import import RecordingImportStore, _valid_timeline, create_recording_import_router


OWNER = 'http://127.0.0.1:8000'
ROUTE = '/api/prototype/inputs'


def require_owner(request: Request):
    if request.headers.getlist('origin') != [OWNER]:
        raise HTTPException(403)


class RecordingTimelineTests(unittest.TestCase):
    def test_dimensions_match_native_bgr24_frame_byte_cap(self):
        valid = {'width': 4096, 'height': 2730, 'media_zero_pts': 0,
                 'time_base_num': 1, 'time_base_den': 10_240}
        self.assertTrue(_valid_timeline(valid))
        self.assertFalse(_valid_timeline({**valid, 'height': 2731}))
        self.assertFalse(_valid_timeline({**valid, 'height': 3072}))


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools required')
class RecordingImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.media_dir.cleanup)
        path = Path(cls.media_dir.name) / 'fixture.mp4'
        subprocess.run([shutil.which('ffmpeg'), '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
                        'testsrc2=size=96x64:rate=12:duration=1', '-an', '-c:v', 'libx264',
                        '-threads', '1', '-movflags', '+faststart', str(path)],
                       check=True, capture_output=True, timeout=15)
        cls.fixture = path.read_bytes()
        cls.ffprobe = Path(shutil.which('ffprobe'))

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / 'imports'
        self.store = RecordingImportStore(self.root, self.ffprobe, max_bytes=len(self.fixture))
        app = FastAPI()
        app.include_router(create_recording_import_router(
            self.store, require_owner, lambda item: {**item.public_view(), 'configured': True}))
        self.client = TestClient(app, base_url=OWNER)
        self.addCleanup(self.client.close)

    def upload(self, payload=None, **overrides):
        headers = {'Origin': OWNER, 'Content-Type': 'video/mp4',
                   'X-Recording-Name': quote('Al Aïn road.mp4', safe='')}
        headers.update(overrides)
        return self.client.post(ROUTE, content=self.fixture if payload is None else payload, headers=headers)

    def test_mp4_import_restores_exact_source_and_timeline_after_restart(self):
        response = self.upload()
        self.assertEqual(response.status_code, 201, response.text)
        view = response.json()['input']
        self.assertRegex(view['input_id'], r'^import-[0-9a-f]{32}$')
        self.assertEqual(view['label'], 'Al Aïn road.mp4')
        self.assertEqual(view['input_sha256'], hashlib.sha256(self.fixture).hexdigest())
        self.assertEqual(view['size_bytes'], len(self.fixture))
        self.assertEqual(view['origin_kind'], 'test')
        self.assertEqual((view['width'], view['height']), (96, 64))
        self.assertAlmostEqual(view['duration_seconds'], 1)
        self.assertTrue(view['configured'])
        self.assertNotIn('path', view)
        item, = self.store.list_inputs()
        reopened = RecordingImportStore(self.root, self.ffprobe)
        restored, = reopened.list_inputs()
        self.assertEqual(restored, item)
        self.assertEqual(reopened.find_by_sha256(item.input_sha256), item)
        self.assertEqual(restored.path.read_bytes(), self.fixture)
        self.assertEqual(restored.timeline_binding()['metadata_sha256'], item.metadata_sha256)
        self.assertEqual(restored.timeline_binding()['media_zero_pts'], 0)
        self.assertEqual(set(path.name for path in self.root.iterdir()), {item.input_id})

    def test_rejects_invalid_owner_name_and_content_type_before_staging(self):
        for headers, code in [({'Origin': 'http://127.0.0.1:5180'}, 403),
                              ({'X-Recording-Name': '..%2Ftraffic.mp4'}, 422),
                              ({'X-Recording-Name': '%E0invalid.mp4'}, 422),
                              ({'Content-Type': 'application/octet-stream'}, 415)]:
            with self.subTest(headers=headers):
                self.assertEqual(self.upload(**headers).status_code, code)
        self.assertFalse(self.root.exists())

    def test_rejects_oversized_invalid_or_unfinished_media_without_publishing(self):
        too_large = self.fixture + b'!'
        self.assertEqual(self.upload(too_large).status_code, 413)
        self.assertEqual(self.upload(iter((self.fixture, b'!'))).status_code, 413)
        self.assertEqual(self.upload(b'not an mp4').json()['detail']['code'], 'invalid_mp4_recording')
        self.assertEqual(self.upload(self.fixture[:64]).status_code, 422)
        self.assertEqual(self.upload(b'', **{'Content-Length': '12'}).json()['detail']['code'],
                         'incomplete_recording_upload')
        self.assertFalse(self.store.list_inputs())
        self.assertFalse(list(self.root.iterdir()))

    def test_corrupt_or_out_of_namespace_storage_cannot_enter_catalog(self):
        self.assertEqual(self.upload().status_code, 201)
        item, = self.store.list_inputs()
        manifest_path = item.path.parent / 'manifest.json'
        manifest = json.loads(manifest_path.read_bytes())
        manifest['timeline']['width'] += 1
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        self.assertIsNone(self.store.get(item.input_id))
        self.assertIsNone(self.store.get('../imports/' + item.input_id))
        self.assertFalse(self.store.list_inputs())
