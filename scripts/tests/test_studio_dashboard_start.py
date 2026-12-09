import hashlib
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import studio_dashboard_start as studio


def document(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


class StudioDashboardStartTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.private = self.root / 'studio'
        self.profile_path = self.private / 'runtime/lifecycle/decoder-launch.json'
        self.profile_path.parent.mkdir(parents=True)
        launcher = self.profile_path.with_name('live_decoder_launcher.py')
        launcher.write_bytes(b'local launcher')
        project = self.private / 'verify/project'
        interpreter = project / studio.PYTHON
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
        self.system_id = '123412341234'
        self.profile = {
            'origin': studio.ORIGIN, 'private_root': str(self.private), 'project_root': str(project),
            'ready_for_root_execution': True, 'studio_import_release': {'schema_version': 1},
            'decoder_launcher': {'path': str(launcher), 'sha256': hashlib.sha256(b'local launcher').hexdigest()},
            'system_identifier': self.system_id,
        }
        document(self.profile_path, self.profile)
        self.digest = hashlib.sha256(self.profile_path.read_bytes()).hexdigest()
        self.instance = str(uuid4())
        self.healthy = {'ready': True, 'cpu_auto_started': False, 'contract_sha256': self.digest,
                        'instance_id': self.instance}
        document(self.root / studio.LOCAL_CONFIG, {'profile': str(self.profile_path), 'sha256': self.digest})

    def marker(self):
        data = self.private / 'private-pg/data'
        data.mkdir(parents=True)
        marker = data / 'postmaster.pid'
        marker.write_text(f'55\n{data}\n1767225600\n55437\n\n127.0.0.1\n', encoding='utf-8')
        os.utime(marker, (1767225600, 1767225600))
        directory = self.private / 'lifecycle/instances' / self.instance
        receipt = {'instance_id': self.instance, 'directory': str(directory), 'contract_sha256': self.digest,
                   'api': {'pid': 56, 'created_utc': '2026-01-01T00:00:05Z'},
                   'postgres': {'pid': 55, 'created_utc': '2026-01-01T00:00:00Z',
                                'identity': {'data_directory': str(data), 'port': '55437',
                                             'system_identifier': self.system_id, 'role': 'prototype_owner',
                                             'database': 'prototype_demo'}}}
        document(directory / 'runtime.json', receipt)
        document(self.private / 'lifecycle/current-runtime.json', receipt)
        return marker

    def test_reuses_only_matching_healthy_instance(self):
        with patch.object(studio, 'identity', return_value=self.healthy), patch.object(studio.subprocess, 'run') as run:
            self.assertTrue(studio.ensure_studio(self.root))
            run.assert_not_called()
        with patch.object(studio, 'identity', return_value={**self.healthy, 'contract_sha256': 'different'}):
            with self.assertRaisesRegex(studio.StudioStartError, 'different Studio profile'):
                studio.ensure_studio(self.root)

    def test_launches_exact_pinned_profile_and_confirms_readiness(self):
        with patch.object(studio, 'identity', side_effect=[None, self.healthy]), \
                patch.object(studio.subprocess, 'run', return_value=CompletedProcess([], 0, '', '')) as run:
            self.assertTrue(studio.ensure_studio(self.root))
        self.assertEqual(run.call_args.args[0][-4:], ['start', '--contract', str(self.profile_path),
                                                     '--root-execution-go'])

    def test_fresh_checkout_uses_local_operations_without_contacting_studio(self):
        (self.root / studio.LOCAL_CONFIG).unlink()
        with patch.object(studio, 'identity') as identity:
            self.assertFalse(studio.ensure_studio(self.root))
        identity.assert_not_called()

    def test_changed_profile_fails_before_contacting_any_service(self):
        self.profile_path.write_bytes(b'changed')
        with patch.object(studio, 'identity') as identity:
            with self.assertRaisesRegex(studio.StudioStartError, 'checksum changed'):
                studio.ensure_studio(self.root)
            identity.assert_not_called()

    def test_boot_recovery_preserves_the_verified_marker_bytes(self):
        marker = self.marker()
        data = marker.read_bytes()
        with patch.object(studio, 'cluster_system_id', return_value=self.system_id), patch.object(
                studio, 'windows_state', return_value={'boot': '2026-01-02T00:00:00Z', 'pids': [], 'ports': []}):
            studio.recover_after_reboot(self.root, self.profile, self.digest)
        self.assertFalse(marker.exists())
        archive, = marker.parent.glob('postmaster.pid.stale-*')
        self.assertEqual(archive.read_bytes(), data)

    def test_keeps_marker_for_live_pid_occupied_port_or_same_boot(self):
        marker = self.marker()
        for observed in (
                {'boot': '2026-01-02T00:00:00Z', 'pids': [55], 'ports': []},
                {'boot': '2026-01-02T00:00:00Z', 'pids': [], 'ports': [18086]},
                {'boot': '2026-01-01T00:00:00Z', 'pids': [], 'ports': []},
        ):
            with self.subTest(observed=observed), patch.object(studio, 'cluster_system_id', return_value=self.system_id), \
                    patch.object(studio, 'windows_state', return_value=observed):
                with self.assertRaisesRegex(studio.StudioStartError, 'ownership is uncertain'):
                    studio.recover_after_reboot(self.root, self.profile, self.digest)
                self.assertTrue(marker.is_file())
