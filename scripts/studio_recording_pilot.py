"""Run the recording classifier selected by the sealed run manifest."""

import hashlib
import json
import os
from pathlib import Path
import re
import sys
from uuid import UUID


# This launcher also runs before the isolated legacy pilot has its module path.
# List policies in order of runtime capability so older launchers fail closed.
DEFAULT_UVH26_POLICY = 'uvh26_revised_matching'
UVH26_POLICIES = ('uvh26', 'uvh26_query_aware', DEFAULT_UVH26_POLICY)
ZERO_SHOT_POLICY = 'siglip2_zero_shot'
TRAINED_HEAD_POLICY = 'siglip2_trained_head'
ZERO_SHOT_POLICIES = (ZERO_SHOT_POLICY, TRAINED_HEAD_POLICY)
ZERO_SHOT_RUNTIME = '.toolchain/crop-classifiers/.venv'
ZERO_SHOT_RUNTIME_MANIFEST = '.toolchain/studio-zero-shot-runtime.json'


def recording_policy(run, configured, zero_shot=False):
    status = json.loads((run / 'status.json').read_bytes())
    manifest_data = (run / 'manifest.json').read_bytes()
    if hashlib.sha256(manifest_data).hexdigest() != status['run_manifest_sha256']:
        raise ValueError('Recording pilot policy manifest does not match the sealed run')
    policy = json.loads(manifest_data).get('recording_pilot_policy')
    if policy != status.get('recording_pilot_policy') or policy not in (None, 'adaptive', *UVH26_POLICIES, *ZERO_SHOT_POLICIES):
        raise ValueError('Unsupported sealed recording pilot policy')
    if policy in ZERO_SHOT_POLICIES and zero_shot is not True:
        raise ValueError('Zero-shot recording classification is unavailable in this runtime')
    if policy in UVH26_POLICIES and (configured not in UVH26_POLICIES or
                                     UVH26_POLICIES.index(configured) < UVH26_POLICIES.index(policy)):
        raise ValueError('UVH-26 recording classification is unavailable in this runtime')
    if policy == 'adaptive' and configured not in ('adaptive', *UVH26_POLICIES):
        raise ValueError('Adaptive recording policy is unavailable in this runtime')
    return policy


def main():
    runtime = Path(__file__).resolve().parent
    source_checkout = sys.argv[1:2] == ['--source-checkout']
    if source_checkout:
        project = runtime.parent
        private = project / 'data/studio'
        config = {'model': str(private / 'tinyclip'), 'policy': DEFAULT_UVH26_POLICY, 'zero_shot': True}
        run_id, projection_id, request_id = sys.argv[2:]
    else:
        private = runtime.parent
        project = private / 'verify/project'
        config = json.loads((runtime / 'recording-pilot.json').read_bytes())
        run_id, projection_id, request_id = sys.argv[1:]
    if str(UUID(run_id)) != run_id or str(UUID(request_id)) != request_id or not re.fullmatch(r'[0-9a-f]{64}', projection_id):
        raise ValueError('Invalid recording pilot identity')
    run = private / 'runs' / run_id
    report_root = private if source_checkout else project
    trajectory = report_root / 'data/recording-reports' / run_id / 'trajectory-cache' / (projection_id + '.ndjson')
    request = run / ('.pilot-request-' + request_id + '.json')
    policy = recording_policy(run, config.get('policy'), config.get('zero_shot'))
    sys.dont_write_bytecode = True
    if policy in UVH26_POLICIES:
        device = os.environ.get('ALAIN_UVH26_DEVICE')
        if (device not in ('cuda', 'cpu') or
                Path(sys.prefix).resolve() != (project / '.toolchain/uvh26/.venv').resolve()):
            raise ValueError('Set up the isolated UVH-26 recording classification runtime')
        # The shared worker environment hides GPUs by default for live CPU workers.
        os.environ['CUDA_VISIBLE_DEVICES'] = '0' if device == 'cuda' else ''
    elif policy in ZERO_SHOT_POLICIES:
        device = os.environ.get('ALAIN_ZERO_SHOT_DEVICE')
        if (device not in ('cuda', 'cpu') or
                Path(sys.prefix).resolve() != (project / ZERO_SHOT_RUNTIME).resolve()):
            raise ValueError('Set up the isolated zero-shot recording classification runtime')
        os.environ['CUDA_VISIBLE_DEVICES'] = '0' if device == 'cuda' else ''
    elif source_checkout:
        sys.path.append(str(project / '.toolchain/studio-pilot'))
    else:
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
    if policy in UVH26_POLICIES or policy in ZERO_SHOT_POLICIES:
        from collections import Counter

        from study_classification.recording_visual_classification import MAX_FACTS_BYTES
        from study_classification.visual_pilot_crops import _read

        if policy in ZERO_SHOT_POLICIES:
            from study_classification.recording_zero_shot import run_observed_zero_shot as classify_tracks
            classifier = 'trained-head' if policy == TRAINED_HEAD_POLICY else 'zero-shot'
        else:
            from study_classification.recording_uvh26 import run_observed_uvh26 as classify_tracks
            classifier = 'UVH-26'
        facts = json.loads(_read(request, MAX_FACTS_BYTES))
        receipt = classify_tracks(run, trajectory, facts, project, device=device)
        counts = Counter(row['study_class'] for row in receipt['payload']['rows'])
        print(f'Published {sum(counts.values())} {classifier} motor-track results on {device}: {dict(sorted(counts.items()))}')
        if 'processing' in receipt['payload']:
            print(f"{receipt['payload']['policy']['policy_id']} processing: {receipt['payload']['processing']}")
        return 0

    from study_classification.recording_visual_classification import main as classify
    arguments = ['--run-directory', str(run), '--trajectory', str(trajectory),
                 '--facts-file', str(request), '--model-dir', config['model']]
    if policy == 'adaptive':
        arguments.extend(('--policy', 'adaptive'))
    return classify(arguments)


if __name__ == '__main__':
    raise SystemExit(main())
