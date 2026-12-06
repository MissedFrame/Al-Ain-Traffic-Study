"""Start the explicitly configured, local Studio alongside the owner dashboard."""

from datetime import datetime
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import UUID, uuid4


ORIGIN = 'http://127.0.0.1:18086'
LOCAL_CONFIG = Path('data/runtime/studio-dashboard.json')
PYTHON = Path('.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe')
PG_CONTROL = Path('.toolchain/postgresql/pgsql/bin/pg_controldata.exe')
STALE_ERROR = 'Stale postmaster PID; explicit root reconciliation required'
FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class StudioStartError(RuntimeError):
    """The installed Studio could not be safely started."""


def require(condition, message):
    if not condition:
        raise StudioStartError(message)


def stamp(value):
    try:
        result = datetime.fromisoformat(value)
        require(result.tzinfo is not None, 'Studio startup evidence is missing a UTC offset.')
        return result.timestamp()
    except (TypeError, ValueError):
        raise StudioStartError('Studio startup evidence has an invalid timestamp.') from None


def file_bytes(path, limit):
    absolute = path.absolute()
    require(absolute.resolve(strict=True) == absolute, 'Studio startup files must use their canonical local paths.')
    for part in (absolute, *absolute.parents):
        entry = part.lstat()
        require(not part.is_symlink() and not getattr(entry, 'st_file_attributes', 0) & 0x400,
                'Studio startup paths must be local and free of reparse points.')
    require(absolute.is_file() and absolute.stat().st_size <= limit, 'Studio startup file exceeds its expected bounds.')
    with absolute.open('rb') as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, 'Studio startup file exceeds its expected bounds.')
    return data


def read_json(path, limit=64 * 1024):
    document = json.loads(file_bytes(path, limit).decode('utf-8-sig'))
    require(isinstance(document, dict), 'Unexpected Studio startup file format.')
    return document


def identity():
    client = HTTPConnection('127.0.0.1', 18086, timeout=3)
    try:
        client.request('GET', '/__prototype_lifecycle')
        with client.getresponse() as response:
            require(response.status == 200, 'Private port 18086 has an unexpected lifecycle response.')
            data = response.read(8192)
    except ConnectionRefusedError:
        return None
    finally:
        client.close()
    result = json.loads(data)
    require(isinstance(result, dict), 'Private port 18086 has an unexpected lifecycle response.')
    return result


def ready(state, profile_sha):
    if state is None or state.get('ready') is not True or state.get('contract_sha256') != profile_sha:
        return False
    instance = state.get('instance_id')
    try:
        return isinstance(instance, str) and str(UUID(instance)) == instance and state.get('cpu_auto_started') is False
    except ValueError:
        return False


def windows_state():
    shell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    probe = ("$ErrorActionPreference='Stop'; "
             "$boot=(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o'); "
             "$processes=@(Get-Process | Select-Object -ExpandProperty Id); "
             "$ports=@(Get-NetTCPConnection -State Listen | Where-Object LocalPort -in @(55437,18086) "
             "| Select-Object -ExpandProperty LocalPort); "
             "@{boot=$boot;pids=$processes;ports=$ports}|ConvertTo-Json -Compress")
    result = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-Command', probe],
                            check=True, capture_output=True, text=True, timeout=20, creationflags=FLAGS)
    return json.loads(result.stdout)


def cluster_system_id(root, data):
    run = subprocess.run([str(root / PG_CONTROL), '-D', str(data)], check=True, capture_output=True,
                         text=True, timeout=10, creationflags=FLAGS,
                         env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'})
    result = re.search(r'^Database system identifier:\s+(\d+)\s*$', run.stdout, re.MULTILINE)
    require(result, 'Cannot verify the identity of the stopped private PostgreSQL cluster.')
    return result.group(1)


def recover_after_reboot(root, profile, profile_sha):
    """Preserve one owned PG marker only when boot and lifecycle evidence prove it stale."""
    private = Path(profile['private_root'])
    data = private / 'private-pg/data'
    marker = data / 'postmaster.pid'
    original = file_bytes(marker, 4096)
    lines = original.decode('utf-8').splitlines()
    require(len(lines) >= 6 and all(re.fullmatch(r'[1-9][0-9]{0,14}', lines[i]) for i in (0, 2))
            and Path(lines[1]).resolve(strict=True) == data.resolve(strict=True)
            and lines[3] == '55437' and lines[5] == '127.0.0.1',
            'Private PostgreSQL startup marker has an unexpected identity.')
    postgres_pid, started = int(lines[0]), int(lines[2])
    receipt = read_json(private / 'lifecycle/current-runtime.json')
    instance = str(UUID(receipt['instance_id']))
    instance_dir = private / 'lifecycle/instances' / instance
    postgres, api = receipt['postgres'], receipt['api']
    pg_identity = postgres['identity']
    system_id = str(profile['system_identifier'])
    require(receipt['contract_sha256'] == profile_sha and receipt['instance_id'] == instance
            and Path(receipt['directory']) == instance_dir
            and read_json(instance_dir / 'runtime.json') == receipt
            and postgres['pid'] == postgres_pid and type(api['pid']) is int and api['pid'] > 0
            and abs(stamp(postgres['created_utc']) - started) < 30
            and Path(pg_identity['data_directory']).resolve(strict=True) == data.resolve(strict=True)
            and pg_identity['port'] == '55437' and pg_identity['system_identifier'] == system_id
            and pg_identity['database'] == 'prototype_demo' and pg_identity['role'] == 'prototype_owner',
            'The PostgreSQL startup marker does not match the installed Studio receipt.')
    require(cluster_system_id(root, data) == system_id, 'Private PostgreSQL cluster identity changed.')
    observed = windows_state()
    boot = stamp(observed['boot'])
    require(started < boot and marker.stat().st_mtime < boot and stamp(api['created_utc']) < boot
            and not {postgres_pid, api['pid']}.intersection(observed['pids'])
            and not {55437, 18086}.intersection(observed['ports'])
            and file_bytes(marker, 4096) == original,
            'Private Studio process ownership is uncertain. Keep the startup marker for inspection.')
    marker.rename(data / ('postmaster.pid.stale-' + uuid4().hex))
    print('Recovered the private PostgreSQL startup marker from the previous Windows boot.', flush=True)


def ensure_studio(root):
    config_path = root / LOCAL_CONFIG
    if not config_path.exists():
        print('No local Studio profile is configured. Recording and reports require a provisioned Studio.', flush=True)
        return
    config = read_json(config_path)
    profile_path, expected_sha = Path(config['profile']), config['sha256']
    require(profile_path.is_absolute() and profile_path.name == 'decoder-launch.json' and
            profile_path.parent.name == 'lifecycle' and isinstance(expected_sha, str) and
            re.fullmatch(r'[0-9a-f]{64}', expected_sha),
            'Invalid local Studio profile path or checksum.')
    raw = file_bytes(profile_path, 1024 * 1024)
    require(hashlib.sha256(raw).hexdigest() == expected_sha, 'Local Studio profile checksum changed.')
    profile = json.loads(raw.decode('utf-8-sig'))
    private, project = Path(profile['private_root']), Path(profile['project_root'])
    require(profile['origin'] == ORIGIN and profile['ready_for_root_execution'] is True
            and bool(profile.get('studio_import_release')) and private.is_absolute() and
            profile_path.parent.parent.parent == private and project == private / 'verify/project',
            'Local Studio profile is outside the expected private installation.')
    launcher = Path(profile['decoder_launcher']['path'])
    require(launcher == profile_path.with_name('live_decoder_launcher.py') and
            hashlib.sha256(file_bytes(launcher, 1024 * 1024)).hexdigest() == profile['decoder_launcher']['sha256'],
            'Local Studio launcher checksum changed.')
    state = identity()
    if state is not None:
        require(ready(state, expected_sha), 'A different Studio profile owns port 18086. Stop that profile before starting this dashboard.')
        print('Private Studio is ready on localhost.', flush=True)
        return
    interpreter = project / PYTHON
    require(interpreter.is_file() and interpreter.resolve() == interpreter, 'Private Studio Python is unavailable.')
    command = [str(interpreter), '-I', '-S', str(launcher), 'start', '--contract', str(profile_path), '--root-execution-go']

    def launch():
        return subprocess.run(command, cwd=project, capture_output=True, text=True, timeout=120, creationflags=FLAGS)

    result = launch()
    if result.returncode and os.name == 'nt' and STALE_ERROR in result.stderr:
        recover_after_reboot(root, profile, expected_sha)
        result = launch()
    if result.returncode:
        print(result.stderr.strip(), flush=True)
        raise StudioStartError('Private Studio did not start. See the launcher error above.')
    require(ready(identity(), expected_sha), 'Private Studio launched without a matching readiness response.')
    print('Private Studio is ready on localhost.', flush=True)
