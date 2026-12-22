"""Read acceleration must preserve file authority and recovery admission."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from traffic_api import prototype_run_controller
from traffic_api.prototype_run_controller import PrototypeRunError
from traffic_api.recording_import import RecordingImportStore
from test_prototype_workflow_api import controller_boundary_fixture


def _finished(root, n):
    run_id = str(UUID(int=n))
    directory = root / 'runs' / run_id
    directory.mkdir()
    (directory / 'manifest.json').write_text(json.dumps(
        dict(run_id=run_id, created_at='2026-01-01T00:00:00Z')), encoding='utf-8')
    (directory / 'status.json').write_text(json.dumps(
        dict(run_id=run_id, state='completed', drain_state='drained')), encoding='utf-8')
    return run_id


class RunCatalogTests(unittest.TestCase):
    def test_paginate_on_ties_without_reopening_unrelated_history(self):
        with controller_boundary_fixture() as fixture:
            ids = [_finished(fixture.root, i) for i in range(1, 42)][::-1]
            controller = fixture.controller
            first = controller.list_runs(limit=10)
            self.assertEqual([r['run_id'] for r in first['items']], ids[:10])
            self.assertEqual(first['next_cursor'], ids[9])
            # Live status remains authoritative even when ordering is cached.
            path = fixture.root / 'runs' / ids[10] / 'status.json'
            path.write_text(json.dumps(dict(run_id=ids[10], state='draining', drain_state='pending')))
            with patch.object(prototype_run_controller, '_read', wraps=prototype_run_controller._read) as read:
                second = controller.list_runs(limit=5, cursor=first['next_cursor'])
                self.assertEqual([r['run_id'] for r in second['items']], ids[10:15])
                self.assertEqual(second['items'][0]['state'], 'draining')
                self.assertEqual(read.call_count, 10)
            self.assertIsNone(controller.list_runs(limit=7, cursor=ids[-8])['next_cursor'])
            self.assertEqual(controller.list_runs(cursor=ids[-1])['items'], [])
            with self.assertRaises(PrototypeRunError) as error:
                controller.list_runs(cursor=str(uuid4()))
            self.assertEqual(error.exception.status_code, 422)

    def test_external_publication_and_stale_cursor_are_reconciled(self):
        with controller_boundary_fixture() as fixture:
            older = _finished(fixture.root, 1)
            controller = fixture.controller
            self.assertEqual(controller.list_runs()['items'][0]['run_id'], older)
            newer = _finished(fixture.root, 2)
            self.assertEqual(controller.list_runs(limit=1)['next_cursor'], newer)
            (fixture.root / 'runs' / newer).rename(fixture.root / 'moved')
            with self.assertRaises(PrototypeRunError) as error:
                controller.list_runs(cursor=newer)
            self.assertEqual(error.exception.status_code, 422)

    def test_cached_completed_status_cannot_override_an_unresolved_run(self):
        with controller_boundary_fixture() as fixture:
            run_id = _finished(fixture.root, 1)
            controller = fixture.controller
            self.assertEqual(controller.list_runs()['items'][0]['state'], 'completed')
            status = fixture.root / 'runs' / run_id / 'status.json'
            status.write_text(json.dumps(dict(run_id=run_id, state='interrupted', drain_state='unknown')))
            with self.assertRaises(PrototypeRunError) as error:
                controller.start(dict(operation_id=str(uuid4()), input_id='fixture',
                                      expected_config_sha256=fixture.config.config_sha256))
            self.assertEqual(error.exception.code, 'run_busy_or_undrained')
            self.assertEqual(fixture.spawns, [])


class ImportCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = RecordingImportStore(self.root, self.root / 'dummy-probe')

    def publish(self, payload):
        stage = self.root / '.staging'
        stage.mkdir()
        (stage / 'source.mp4').write_bytes(payload)
        return self.store._publish(stage, 'import-' + uuid4().hex, 'sample.mp4',
            hashlib.sha256(payload).hexdigest(), len(payload),
            dict(width=640, height=480, media_zero_pts=0, time_base_num=1, time_base_den=30), 1.)

    def test_sha_lookup_and_manifest_reuse(self):
        imports = [self.publish(bytes([i])) for i in range(10)]
        expected = tuple(sorted(imports, key=lambda item: (item.created_at, item.input_id), reverse=True))
        self.assertEqual(self.store.list_inputs(), expected)
        with patch.object(self.store, 'get', wraps=self.store.get) as get:
            self.assertEqual(self.store.list_inputs(), expected)
            get.assert_not_called()
            self.assertEqual(self.store.find_by_sha256(imports[3].input_sha256), imports[3])
            get.assert_called_once_with(imports[3].input_id)
        self.assertIsNone(self.store.find_by_sha256('0' * 64))
        self.assertEqual(len(list(self.root.iterdir())), 10)

    def test_newest_valid_duplicate_and_repair(self):
        self.publish(b'same')
        self.assertEqual(len(self.store.list_inputs()), 1)
        self.publish(b'same')
        first, second = self.store.list_inputs()
        self.assertEqual(self.store.find_by_sha256(first.input_sha256), first)
        manifest = first.path.with_name('manifest.json')
        original = manifest.read_bytes()
        manifest.write_bytes(b'corrupt')
        self.assertEqual(self.store.find_by_sha256(first.input_sha256), second)
        self.assertEqual(self.store.list_inputs(), (second,))
        manifest.write_bytes(original)
        self.assertEqual(self.store.list_inputs(), (first, second))
        self.assertEqual(self.store.find_by_sha256(first.input_sha256), first)
        first.path.write_bytes(b'incorrect size')
        self.assertEqual(self.store.list_inputs(), (second,))
