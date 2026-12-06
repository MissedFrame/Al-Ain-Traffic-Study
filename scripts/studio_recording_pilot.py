"""Isolated local CPU runner for the recording classification pilot."""

import hashlib
import json
import os
from pathlib import Path
import re
import sys
from uuid import UUID


def recording_policy(run, configured):
    status = json.loads((run / 'status.json').read_bytes())
    manifest_data = (run / 'manifest.json').read_bytes()
    if hashlib.sha256(manifest_data).hexdigest() != status['run_manifest_sha256']:
        raise ValueError('Recording pilot policy manifest does not match the sealed run')
    policy = json.loads(manifest_data).get('recording_pilot_policy')
    if policy != status.get('recording_pilot_policy') or policy not in (None, 'adaptive'):
        raise ValueError('Unsupported sealed recording pilot policy')
    if policy == 'adaptive' and configured != 'adaptive':
        raise ValueError('Adaptive recording policy is unavailable in this runtime')
    return policy


def main():
    runtime = Path(__file__).resolve().parent
    private = runtime.parent
    project = private / 'verify/project'
    config = json.loads((runtime / 'recording-pilot.json').read_bytes())
    run_id, projection_id, request_id = sys.argv[1:]
    if str(UUID(run_id)) != run_id or str(UUID(request_id)) != request_id or not re.fullmatch(r'[0-9a-f]{64}', projection_id):
        raise ValueError('Invalid recording pilot identity')
    run = private / 'runs' / run_id
    trajectory = project / 'data/recording-reports' / run_id / 'trajectory-cache' / (projection_id + '.ndjson')
    request = run / ('.pilot-request-' + request_id + '.json')
    sys.dont_write_bytecode = True
    for name, digest in config['source'].items():
        path = runtime / 'pilot-source' / name
        if path.resolve(strict=True) != path or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('Recording pilot source changed')
    sys.path.extend([str(runtime / 'pilot-source'), config['deps'], config['vision_packages']])

    def guard(event, args):
        if event in {'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'}:
            raise PermissionError('Recording pilot is local and offline')
        if event == 'open':
            name, mode, flags = args
            if not isinstance(name, (str, bytes, os.PathLike)):
                return
            if (any(char in (mode or '') for char in 'wax+') or
                    flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)):
                if not Path(os.fsdecode(name)).resolve().is_relative_to(private):
                    raise PermissionError('Recording pilot writes are private')

    sys.addaudithook(guard)
    from study_classification.recording_visual_classification import main as classify

    arguments = ['--run-directory', str(run), '--trajectory', str(trajectory),
                 '--facts-file', str(request), '--model-dir', config['model']]
    if recording_policy(run, config.get('policy')) == 'adaptive':
        arguments.extend(('--policy', 'adaptive'))
    return classify(arguments)


if __name__ == '__main__':
    raise SystemExit(main())
