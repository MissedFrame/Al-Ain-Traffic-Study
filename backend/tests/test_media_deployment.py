"""Relay deployment contract: parsed configs and isolated external-command fakes.

No test invokes WSL, Docker, a daemon, a camera or a network endpoint. PowerShell
executes the real wrapper with its external command boundaries replaced.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
IMAGE = ('bluenviron/mediamtx:1.21.3@sha256:'
         'a620222875948ed1a9c7706d8089a82a09bb33726e3b2cfbfddbc8959aee95dd')


class RelayConfigurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compose = yaml.safe_load((ROOT / 'compose.media.yaml').read_text('utf-8'))
        cls.relay = cls.compose['services']['relay']
        cls.config = yaml.safe_load((ROOT / 'config/mediamtx.container.yml').read_text('utf-8'))

    def test_only_pinned_linux_relay_has_bounded_unprivileged_runtime(self):
        self.assertEqual(set(self.compose['services']), {'relay'})
        self.assertEqual(self.relay['image'], IMAGE)
        self.assertEqual(self.relay['platform'], 'linux/amd64')
        self.assertEqual(self.relay['restart'], 'no')
        self.assertEqual(self.relay['user'], '65532:65532')
        self.assertIs(self.relay['read_only'], True)
        self.assertEqual(self.relay['cap_drop'], ['ALL'])
        self.assertEqual(self.relay['security_opt'], ['no-new-privileges:true'])
        self.assertEqual(self.relay['cpus'], 1)
        self.assertEqual(str(self.relay['mem_limit']).lower(), '256m')
        self.assertEqual(self.relay['pids_limit'], 128)
        for forbidden in ('privileged', 'devices', 'gpus', 'cap_add', 'pid', 'ipc', 'deploy'):
            self.assertNotIn(forbidden, self.relay)

    def test_only_loopback_tcp_ports_and_dedicated_bridge_are_exposed(self):
        self.assertEqual(set(self.relay['ports']), {
            '127.0.0.1:8554:8554/tcp', '127.0.0.1:8888:8888/tcp',
            '127.0.0.1:9997:9997/tcp',
        })
        self.assertEqual(len(self.relay['ports']), 3)
        self.assertNotIn('network_mode', self.relay)
        self.assertEqual(self.relay['networks'], ['relay'])
        self.assertEqual(set(self.compose['networks']), {'relay'})
        bridge = self.compose['networks']['relay']
        self.assertEqual(bridge['driver'], 'bridge')
        self.assertEqual(bridge['ipam']['config'], [
            {'subnet': '172.31.240.0/28', 'gateway': '172.31.240.1'},
        ])

    def test_only_container_config_is_mounted_readonly_without_host_creation(self):
        self.assertEqual(self.relay['command'], ['/mediamtx.yml'])
        self.assertEqual(self.relay['volumes'], [{
            'type': 'bind', 'source': './config/mediamtx.container.yml',
            'target': '/mediamtx.yml', 'read_only': True,
            'bind': {'create_host_path': False},
        }])
        settings = [line.strip() for line in
                    (ROOT / 'config/mediamtx.container.env').read_text('utf-8').splitlines()
                    if line.strip() and not line.lstrip().startswith('#')]
        self.assertEqual(settings, [], 'Relay env file must not import or override host settings')
        self.assertNotIn('env_file', self.relay)

    def test_compose_requires_explicit_verified_profile_content_hash_label(self):
        label = self.relay['labels']['org.alain.media.profile-sha256']
        self.assertTrue(label.startswith('${MEDIAMTX_PROFILE_SHA256:?'))
        self.assertTrue(label.endswith('}'))

    def test_auth_permissions_are_limited_to_gateway_loopback_and_one_camera(self):
        self.assertEqual(self.config['authMethod'], 'internal')
        users = self.config['authInternalUsers']
        self.assertEqual(len(users), 1)
        self.assertEqual(set(users[0]['ips']), {'172.31.240.1', '127.0.0.1', '::1'})
        permissions = {(p['action'], p.get('path')) for p in users[0]['permissions']}
        self.assertEqual(permissions, {
            ('publish', 'alain-camera-01'), ('read', 'alain-camera-01'), ('api', None),
        })
        self.assertEqual(len(users[0]['permissions']), 3)
        self.assertEqual(self.config['apiTrustedProxies'], [])

    def test_camera_remains_explicit_publisher_with_only_required_protocols(self):
        self.assertEqual(self.config['paths'], {
            'alain-camera-01': {'source': 'publisher', 'sourceOnDemand': False, 'record': False},
        })
        for protocol, address in [('rtsp', ':8554'), ('hls', ':8888'), ('api', ':9997')]:
            self.assertIs(self.config[protocol], True)
            self.assertEqual(self.config[protocol + 'Address'], address)
        self.assertEqual(self.config['rtspTransports'], ['tcp'])
        for feature in ('webrtc', 'rtmp', 'srt', 'moq', 'metrics', 'pprof', 'playback'):
            self.assertIs(self.config[feature], False)
        self.assertFalse(any(k.lower().startswith('runon') for k in self.config))
        self.assertFalse(any(k.lower().startswith('runon') for k in self.config['paths']['alain-camera-01']))


# The script is copied under a spaced path to exercise argument boundaries. The
# fakes throw for unknown invocations rather than falling back to real programs.
HARNESS = r'''
$ErrorActionPreference = 'Stop'
$global:relayTrace = [System.Collections.Generic.List[object]]::new()
$global:relayCreated = $false
$global:relayId = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
$global:relayHash = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
$global:relayRoot = '/mnt/c/Relay Test Project With Spaces'
$global:relayImage = 'bluenviron/mediamtx:1.21.3@sha256:a620222875948ed1a9c7706d8089a82a09bb33726e3b2cfbfddbc8959aee95dd'
function global:Get-Command {
    param([string]$Name, [string]$ErrorAction)
    if ($env:RELAY_CASE -eq 'missing-wsl') { throw 'wsl.exe is unavailable (test)' }
    if ($Name -ne 'wsl.exe') { throw "Unexpected command discovery: $Name" }
    return [pscustomobject]@{ Name = 'wsl.exe' }
}
function global:wsl.exe {
    $call = @($args)
    $global:relayTrace.Add([pscustomobject]@{ kind = 'wsl'; argv = $call })
    $global:LASTEXITCODE = 0
    if ($call -contains 'wslpath') {
        if ($env:RELAY_CASE -eq 'path-failure') { $global:LASTEXITCODE = 8; return '/bad' }
        return '/mnt/c/Relay Test Project With Spaces'
    }
    if ($call -contains 'version') {
        if ($env:RELAY_CASE -eq 'daemon-failure') { $global:LASTEXITCODE = 7; return '' }
        if ($env:RELAY_CASE -eq 'version-130') { $global:LASTEXITCODE = 130; return '' }
        $engine = @{ Os = 'linux'; Arch = 'amd64'; Version = '29.1.3' }
        if ($env:RELAY_CASE -eq 'wrong-os') { $engine.Os = 'windows' }
        if ($env:RELAY_CASE -eq 'wrong-arch') { $engine.Arch = 'arm64' }
        if ($env:RELAY_CASE -eq 'old-engine') { $engine.Version = '27.5.1' }
        return ($engine | ConvertTo-Json -Compress)
    }
    if ($call -contains 'compose') {
        if ($call -contains 'config') {
            if ($call -contains '--hash') { return ('relay ' + $global:relayHash) }
            return (@{ services = @{ relay = @{ image = $global:relayImage } } } | ConvertTo-Json -Depth 5 -Compress)
        }
        if ($call -contains 'up') {
            if ($env:RELAY_CASE -eq 'compose-failure') { $global:LASTEXITCODE = 9; return '' }
            $global:relayCreated = $true
            return 'mock compose up'
        }
        if ($call -contains 'ps') { return 'mock compose ps' }
        throw 'Unexpected compose operation in test'
    }
    if ($call -contains 'container' -and $call -contains 'ls') {
        if ($env:RELAY_CASE -in @('success','compose-failure') -and -not $global:relayCreated) { return }
        if ($env:RELAY_CASE -eq 'ambiguous') { return @($global:relayId, ('c' * 64)) }
        return $global:relayId
    }
    if ($call -contains 'inspect') {
        $labels = @{
            'com.docker.compose.project' = 'alain-media'
            'com.docker.compose.service' = 'relay'
            'com.docker.compose.project.working_dir' = $global:relayRoot
            'com.docker.compose.project.config_files' = "$global:relayRoot/compose.media.yaml"
            'com.docker.compose.config-hash' = $global:relayHash
            'org.alain.media.profile-sha256' = $env:RELAY_PROFILE_HASH
        }
        $image = $global:relayImage
        $mount = @{ Type = 'bind'; Source = "$global:relayRoot/config/mediamtx.container.yml"; Target = '/mediamtx.yml'; ReadOnly = $true }
        switch ($env:RELAY_CASE) {
            'foreign-project' { $labels['com.docker.compose.project'] = 'cvat' }
            'foreign-workspace' { $labels['com.docker.compose.project.working_dir'] = '/mnt/c/Other Project' }
            'drifted-hash' { $labels['com.docker.compose.config-hash'] = ('c' * 64) }
            'wrong-image' { $image = 'unrelated:latest' }
            'writable-mount' { $mount.ReadOnly = $false }
            'missing-profile-label' { $labels.Remove('org.alain.media.profile-sha256') }
            'wrong-profile-label' { $labels['org.alain.media.profile-sha256'] = ('c' * 64) }
        }
        return (@{
            Id = $global:relayId; Name = '/alain-traffic-mediamtx'
            Config = @{ Image = $image; Labels = $labels }
            HostConfig = @{ Mounts = @($mount) }
            State = @{ Running = ($env:RELAY_CASE -ne 'stopped') }
        } | ConvertTo-Json -Depth 8 -Compress)
    }
    if ($call -contains 'wait') {
        if ($env:RELAY_CASE -eq 'wait-command-failure') { $global:LASTEXITCODE = 6; return '' }
        if ($env:RELAY_CASE -eq 'wait-130') { $global:LASTEXITCODE = 130; return '' }
        if ($env:RELAY_CASE -eq 'container-failure') { return '137' }
        if ($env:RELAY_CASE -eq 'restarted-after-wait') {
            # The awaited run stopped. Another explicit Start now reuses the
            # same container ID before the original wrapper returns.
            $global:relayTrace.Add([pscustomobject]@{ kind = 'new-explicit-run'; id = $global:relayId })
        }
        return '0'
    }
    if ($call -contains 'start' -or $call -contains 'stop' -or $call -contains 'logs') {
        if ($call -contains 'start' -and $env:RELAY_CASE -eq 'start-130') {
            $global:LASTEXITCODE = 130; return ''
        }
        return 'mock container operation'
    }
    throw ('Unexpected WSL invocation: ' + ($call -join '|'))
}
function global:Invoke-RestMethod {
    param([string]$Uri, [int]$TimeoutSec)
    $global:relayTrace.Add([pscustomobject]@{ kind = 'api'; uri = $Uri; timeout = $TimeoutSec })
    if ($env:RELAY_CASE -eq 'bad-api') { return [pscustomobject]@{ unrelated = 'not a paths response' } }
    return [pscustomobject]@{ items = @() }
}
function global:Start-Sleep { param([int]$Milliseconds) }
$ok = $true
$failure = $null
$output = @()
try { $output = @(& $env:RELAY_SCRIPT -Action $env:RELAY_ACTION) }
catch { $ok = $false; $failure = $_.Exception.Message }
[pscustomobject]@{ ok = $ok; error = $failure; output = $output; trace = @($global:relayTrace.ToArray()) } |
    ConvertTo-Json -Depth 10 -Compress
'''


class RelayWrapperFailureTests(unittest.TestCase):
    def run_wrapper(self, case='success', action='Start'):
        shell = shutil.which('pwsh') or shutil.which('powershell')
        self.assertIsNotNone(shell, 'Existing PowerShell is required; no installation is attempted')
        with TemporaryDirectory(prefix='relay test project ') as temporary:
            scripts = Path(temporary) / 'scripts'
            scripts.mkdir()
            target = scripts / 'media-relay.ps1'
            shutil.copyfile(ROOT / 'scripts/media-relay.ps1', target)
            config = Path(temporary) / 'config'
            config.mkdir()
            profile = config / 'mediamtx.container.yml'
            shutil.copyfile(ROOT / 'config/mediamtx.container.yml', profile)
            original_hash = hashlib.sha256(profile.read_bytes()).hexdigest()
            if case == 'changed-profile-bytes':
                # Compose path/service hash stays fixed; only actual bytes change
                # after the existing container's content label was captured.
                profile.write_bytes(profile.read_bytes() + b'\n')
            if case == 'missing-profile-file':
                profile.unlink()
            env = dict(os.environ, RELAY_CASE=case, RELAY_ACTION=action,
                       RELAY_SCRIPT=str(target), RELAY_PROFILE_HASH=original_hash)
            completed = subprocess.run(
                [shell, '-NoProfile', '-NonInteractive', '-Command', HARNESS],
                env=env, capture_output=True, text=True, timeout=15, check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        result['original_profile_sha256'] = original_hash
        return result

    @staticmethod
    def compose_calls(result):
        return [row['argv'] for row in result['trace']
                if row['kind'] == 'wsl' and 'compose' in row['argv']]

    @staticmethod
    def docker_commands(result):
        return [row['argv'][row['argv'].index('docker') + 3:] for row in result['trace']
                if row['kind'] == 'wsl' and 'docker' in row['argv']]

    def mutations(self, result):
        return [call for call in self.docker_commands(result)
                if call[0] in ('start', 'stop') or (call[0] == 'compose' and 'up' in call)]

    def test_missing_wsl_fails_before_any_external_command(self):
        result = self.run_wrapper('missing-wsl')
        self.assertFalse(result['ok'])
        self.assertIn('unavailable', result['error'])
        self.assertEqual(result['trace'], [])

    def test_missing_or_unsupported_engine_never_reaches_compose(self):
        for case in ('daemon-failure', 'wrong-os', 'wrong-arch', 'old-engine'):
            with self.subTest(case=case):
                result = self.run_wrapper(case)
                self.assertFalse(result['ok'])
                self.assertEqual(self.compose_calls(result), [])
                self.assertFalse(any(row['kind'] == 'api' for row in result['trace']))

    def test_path_mapping_failure_never_reaches_compose(self):
        result = self.run_wrapper('path-failure')
        self.assertFalse(result['ok'])
        self.assertIn('project path', result['error'])
        self.assertEqual(self.compose_calls(result), [])

    def test_compose_nonzero_exit_cannot_report_relay_ready(self):
        result = self.run_wrapper('compose-failure')
        self.assertFalse(result['ok'])
        self.assertIn('exit 9', result['error'])
        self.assertFalse(any(row['kind'] == 'api' for row in result['trace']))
        self.assertFalse(any('available on localhost' in str(line) for line in result['output']))

    def test_empty_paths_is_healthy_and_spaced_arguments_use_explicit_unix_engine(self):
        result = self.run_wrapper()
        self.assertTrue(result['ok'], result['error'])
        calls = self.compose_calls(result)
        self.assertTrue(calls)
        call = next(call for call in calls if 'up' in call)
        self.assertEqual(call[call.index('--project-name') + 1], 'alain-media')
        self.assertEqual(call[call.index('--project-directory') + 1], '/mnt/c/Relay Test Project With Spaces')
        self.assertEqual(call[call.index('--file') + 1], '/mnt/c/Relay Test Project With Spaces/compose.media.yaml')
        self.assertEqual(call[call.index('--env-file') + 1], '/mnt/c/Relay Test Project With Spaces/config/mediamtx.container.env')
        self.assertEqual(call[-4:], ['up', '--detach', '--no-recreate', 'relay'])
        for invocation in (row['argv'] for row in result['trace'] if row['kind'] == 'wsl' and 'docker' in row['argv']):
            self.assertEqual(invocation[:3], ['--distribution', 'Ubuntu-24.04', '--exec'])
            self.assertEqual(invocation[invocation.index('--host') + 1], 'unix:///var/run/docker.sock')
            for setting in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'):
                self.assertEqual(invocation[invocation.index(setting) - 1], '-u')
            injected = [arg for arg in invocation if arg.startswith('MEDIAMTX_PROFILE_SHA256=')]
            self.assertEqual(injected, ['MEDIAMTX_PROFILE_SHA256=' + result['original_profile_sha256']])
            self.assertEqual(invocation[invocation.index('docker') - 1], injected[0])
        commands = self.docker_commands(result)
        self.assertIn(['wait', 'a' * 64], commands)
        self.assertEqual(commands[-1], ['wait', 'a' * 64])
        self.assertFalse(any(call[0] == 'stop' for call in commands))

    def test_missing_api_paths_schema_cannot_report_start_success(self):
        result = self.run_wrapper('bad-api')
        self.assertFalse(result['ok'])
        self.assertIn('not reachable', result['error'])
        self.assertEqual(len([row for row in result['trace'] if row['kind'] == 'api']), 20)
        self.assertFalse(any('available on localhost' in str(line) for line in result['output']))
        self.assertEqual(self.docker_commands(result)[-1], ['stop', '--timeout', '10', 'a' * 64])
        self.assertFalse(any(call[0] == 'wait' for call in self.docker_commands(result)))

    def test_stop_targets_only_the_verified_owned_container_id(self):
        result = self.run_wrapper('existing', action='Stop')
        self.assertTrue(result['ok'], result['error'])
        self.assertEqual(self.mutations(result), [['stop', '--timeout', '10', 'a' * 64]])
        self.assertFalse(any(row['kind'] == 'api' for row in result['trace']))

    def test_foreign_ambiguous_or_drifted_container_is_never_mutated(self):
        for action in ('Start', 'Stop'):
            for case in ('foreign-project', 'foreign-workspace', 'drifted-hash',
                         'wrong-image', 'writable-mount', 'ambiguous'):
                with self.subTest(action=action, case=case):
                    result = self.run_wrapper(case, action)
                    self.assertFalse(result['ok'])
                    self.assertEqual(self.mutations(result), [])
                    self.assertFalse(any(row['kind'] == 'api' for row in result['trace']))

    def test_wait_failure_cleans_known_id_but_completed_nonzero_run_is_not_stopped_again(self):
        for case in ('container-failure', 'wait-command-failure'):
            with self.subTest(case=case):
                result = self.run_wrapper(case)
                self.assertFalse(result['ok'])
                expected = [['start', 'a' * 64]]
                if case == 'wait-command-failure':
                    expected.append(['stop', '--timeout', '10', 'a' * 64])
                self.assertEqual(self.mutations(result), expected)
                self.assertIn('137' if case == 'container-failure' else 'exit 6', result['error'])

    def test_completed_wait_does_not_stop_a_new_explicit_run_of_same_container_id(self):
        result = self.run_wrapper('restarted-after-wait')
        self.assertTrue(result['ok'], result['error'])
        restart_index = next(i for i, row in enumerate(result['trace'])
                             if row['kind'] == 'new-explicit-run')
        self.assertEqual(result['trace'][restart_index]['id'], 'a' * 64)
        later = {'trace': result['trace'][restart_index + 1:]}
        self.assertEqual(self.mutations(later), [], 'Old wrapper must not stop the newer explicit run')

    def test_status_rejects_stopped_container_without_querying_api(self):
        result = self.run_wrapper('stopped', 'Status')
        self.assertFalse(result['ok'])
        self.assertIn('stopped', result['error'])
        self.assertEqual(self.mutations(result), [])
        self.assertFalse(any(row['kind'] == 'api' for row in result['trace']))

    def test_status_rejects_malformed_paths_schema_without_mutating_container(self):
        result = self.run_wrapper('bad-api', 'Status')
        self.assertFalse(result['ok'], 'Status must not accept an unrelated JSON response as relay health')
        self.assertEqual(self.mutations(result), [])

    def test_changed_profile_bytes_reject_lifecycle_even_when_compose_hash_is_unchanged(self):
        for action in ('Start', 'Stop'):
            with self.subTest(action=action):
                result = self.run_wrapper('changed-profile-bytes', action)
                self.assertFalse(result['ok'])
                self.assertIn('drift', result['error'])
                self.assertEqual(self.mutations(result), [])

    def test_absent_or_mismatched_container_profile_content_label_cannot_be_mutated(self):
        for action in ('Start', 'Stop'):
            for case in ('missing-profile-label', 'wrong-profile-label'):
                with self.subTest(action=action, case=case):
                    result = self.run_wrapper(case, action)
                    self.assertFalse(result['ok'])
                    self.assertEqual(self.mutations(result), [])

    def test_missing_profile_file_fails_before_any_wsl_command(self):
        result = self.run_wrapper('missing-profile-file')
        self.assertFalse(result['ok'])
        self.assertEqual(result['trace'], [])

    def test_wait_exit_130_is_intentional_cancellation_with_known_id_cleanup(self):
        result = self.run_wrapper('wait-130')
        self.assertTrue(result['ok'], result['error'])
        self.assertIn(['wait', 'a' * 64], self.docker_commands(result))
        self.assertEqual(self.mutations(result), [
            ['start', 'a' * 64], ['stop', '--timeout', '10', 'a' * 64],
        ])
        self.assertTrue(any('after Ctrl+C' in str(line) for line in result['output']))

    def test_exit_130_from_other_commands_remains_failure_not_intentional_stop(self):
        for case in ('version-130', 'start-130'):
            with self.subTest(case=case):
                result = self.run_wrapper(case)
                self.assertFalse(result['ok'])
                self.assertIn('exit 130', result['error'])
                expected = [] if case == 'version-130' else [
                    ['start', 'a' * 64], ['stop', '--timeout', '10', 'a' * 64],
                ]
                self.assertEqual(self.mutations(result), expected)


if __name__ == '__main__':
    unittest.main()
