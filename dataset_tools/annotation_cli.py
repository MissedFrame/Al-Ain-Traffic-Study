"""Local P2 command entry points and exclusive publication of reviewed metadata."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile

from .lifecycle import REVIEW_ARTIFACTS, REVIEW_CHECKS, sha256_file, strict_json_object
from .paths import safe_file, _absolute_path_without_reparse, _validate_relative_path


def _publish(root: Path, relative: str, content: bytes) -> None:
    """Publish complete bytes exclusively. Existing files are never replaced."""
    root = _absolute_path_without_reparse(root)
    parts = _validate_relative_path(relative)
    parent = root.joinpath(*parts[:-1])
    checked_parent = _absolute_path_without_reparse(parent)
    if not checked_parent.is_relative_to(root):
        raise ValueError('Output parent must stay within dataset root')
    destination = checked_parent / parts[-1]
    if os.path.lexists(destination):
        raise ValueError(f'Output already exists; never overwritten: {relative}')
    if os.path.lexists(root / 'dataset_lock.json'):
        raise ValueError('Frozen dataset artifacts cannot be published or changed')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=checked_parent, prefix='.annotation-',
                                         suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _bytes(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                       separators=(',', ':')) + '\n').encode('utf-8')


def _verify_inputs(root: Path, report: dict) -> None:
    hashes = report.get('artifact_hashes')
    if not isinstance(hashes, dict) or not hashes:
        raise ValueError('Annotation validation did not provide input hashes')
    for relative, expected in hashes.items():
        if sha256_file(safe_file(root, relative)) != expected:
            raise ValueError(f'Input changed after validation: {relative}')


def approve_export(root: Path, *, reviewed_by: str, reviewed_at: str,
                   confirm_human_review: bool) -> dict:
    """Bind machine checks and explicit local reviewer attestation to P1 inputs."""
    from .annotation import validate_track_crop_index
    if confirm_human_review is not True:
        raise ValueError('Human review must be explicitly confirmed; the tool cannot perform it')
    if not isinstance(reviewed_by, str) or not reviewed_by.strip() or len(reviewed_by) > 200:
        raise ValueError('reviewed-by must contain 1–200 characters')
    stamp = datetime.fromisoformat(reviewed_at.replace('Z', '+00:00'))
    if stamp.tzinfo is None or stamp.utcoffset() is None or stamp > datetime.now(timezone.utc):
        raise ValueError('reviewed-at must be timezone-aware and not in the future')
    root = Path(root)
    for relative in ('validation/export_validation.json', 'validation/annotation_qa.json', 'dataset_lock.json'):
        if os.path.lexists(root / relative):
            raise ValueError(f'Existing review/freeze artifact is never overwritten: {relative}')
    result = validate_track_crop_index(root)
    if not result.get('valid'):
        return {**result, 'operation': 'approve_rejected', 'ready_for_training': False}
    qa = result.get('qa', {})
    if qa.get('pause_required') is True:
        return {**result, 'valid': False, 'operation': 'approve_rejected',
                'ready_for_training': False, 'errors': [*result.get('errors', []),
                {'code': 'CALIBRATION_REQUIRED', 'message': 'Disagreement exceeds the proposed 10% workflow trigger; recalibrate and independently review a new version before release.'}]}
    _verify_inputs(root, result)
    meta = strict_json_object(safe_file(root, 'dataset_manifest.json'))
    bound_hashes = dict(result['artifact_hashes'])
    bound_hashes['exports/track_crops.jsonl'] = sha256_file(safe_file(root, 'exports/track_crops.jsonl'))
    summary = {'schema_version': 1, 'dataset_version': meta['dataset_version'],
               'taxonomy_version': meta['taxonomy_version'], 'status': 'passed',
               'reviewed_by': reviewed_by.strip(), 'reviewed_at': reviewed_at,
               'input_hashes': bound_hashes, 'counts': result.get('counts', {}), 'qa': qa,
               'scope': 'artifact_integrity_and_declared_human_review_only',
               'representativeness_validated': False}
    handoff = {'schema_version': 1, 'dataset_version': meta['dataset_version'],
               'status': 'passed', 'reviewed_by': reviewed_by.strip(), 'reviewed_at': reviewed_at,
               'artifact_hashes': {path: bound_hashes[path] for path in REVIEW_ARTIFACTS},
               'checks': {check: True for check in REVIEW_CHECKS}}
    # Summary precedes the final handoff marker. Any partial publication is kept
    # for audit; there is no force/overwrite/resume path.
    _publish(root, 'validation/annotation_qa.json', _bytes(summary))
    _verify_inputs(root, {'artifact_hashes': bound_hashes})
    _publish(root, 'validation/export_validation.json', _bytes(handoff))
    return {**result, 'operation': 'approve', 'published': [
        'validation/annotation_qa.json', 'validation/export_validation.json'],
        'ready_for_training': False,
        'message': 'Review handoff published. Dataset freeze and coverage checks are still required.'}


def main(command: str, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='CPU-only annotation metadata tools; no capture, pixel extraction or training')
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--json', action='store_true')
    if command == 'check':
        parser.add_argument('--require-reviewed', action='store_true')
    elif command == 'build':
        parser.add_argument('--reviewed-only', action='store_true', default=True,
                            help='Hard labels always require review; unresolved/N/A records remain in the index')
        parser.add_argument('--write-index', action='store_true')
    elif command == 'validate':
        for option in ('bounds', 'attributes', 'splits'):
            parser.add_argument(f'--verify-{option}', action='store_true', default=True,
                                help='Always enabled; cannot be bypassed')
    elif command == 'approve':
        parser.add_argument('--reviewed-by', required=True)
        parser.add_argument('--reviewed-at', required=True)
        parser.add_argument('--confirm-human-review', action='store_true', required=True)
    elif command == 'prepare-review':
        parser.add_argument('--write-review-pack', action='store_true')
    elif command != 'review':
        raise ValueError('Unknown annotation command')
    args = parser.parse_args(argv)
    try:
        from .annotation import build_blind_review_export, inspect_annotations, validate_track_crop_index
        if command == 'approve':
            result = approve_export(args.root, reviewed_by=args.reviewed_by,
                reviewed_at=args.reviewed_at, confirm_human_review=args.confirm_human_review)
        elif command == 'validate':
            result = validate_track_crop_index(args.root)
        elif command == 'prepare-review':
            result = build_blind_review_export(args.root)
            if args.write_review_pack and result.get('valid'):
                _verify_inputs(args.root, result)
                _publish(args.root, 'exports/blind_review.xml', result['xml'].encode('utf-8'))
                result['published'] = ['exports/blind_review.xml']
            result.pop('xml', None)
        else:
            result = inspect_annotations(args.root, require_reviewed=(command != 'check' or args.require_reviewed))
            if command == 'build' and args.write_index and result.get('valid'):
                _verify_inputs(args.root, result)
                content = b''.join(_bytes(row) for row in result.get('rows', []))
                if not content:
                    raise ValueError('Cannot publish an empty crop index')
                _publish(args.root, 'exports/track_crops.jsonl', content)
                result['published'] = ['exports/track_crops.jsonl']
                # Recheck canonical geometry/provenance after publication.
                result = {**validate_track_crop_index(args.root), 'published': result['published']}
        result['operation'] = result.get('operation', command)
        result['ready_for_training'] = False
        result.pop('rows', None)  # Full rows go only to the explicit private index.
        code = 0 if result.get('valid') else 1
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError) as exc:
        result = {'schema_version': 1, 'valid': False, 'ready_for_training': False,
                  'operation': command, 'errors': [{'code': 'ANNOTATION_COMMAND_ERROR', 'message': str(exc)}]}
        code = 1
    if args.json:
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    else:
        print(f"{command}: {'PASS' if result.get('valid') else 'FAIL'}; ready_for_training=False")
        print(json.dumps(result.get('counts', {}), sort_keys=True))
        for issue in (*result.get('errors', []), *result.get('warnings', [])):
            print(f"{issue['code']}: {issue['message']}")
        if result.get('published'):
            print('Published: ' + ', '.join(result['published']))
    return code


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1], sys.argv[2:]))
