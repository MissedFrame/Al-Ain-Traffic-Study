"""Dependency-free command interfaces for explicitly named local datasets."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .lifecycle import freeze_dataset, initialize_dataset


def main(command: str | None = None, argv: list[str] | None = None) -> int:
    if command is None:
        dispatcher = argparse.ArgumentParser(description='Local dataset tools')
        dispatcher.add_argument('command', choices=['init', 'validate', 'audit', 'freeze'])
        selected, remaining = dispatcher.parse_known_args(argv)
        return main(selected.command, remaining)
    parser = argparse.ArgumentParser(description='Local dataset and draft-taxonomy tools; never capture or train')
    parser.add_argument('--root', type=Path, required=command != 'init')
    if command == 'init':
        parser.add_argument('--dataset-version', required=True)
    parser.add_argument('--json', action='store_true', help='Print a structured report')
    if command in {'validate', 'audit'}:
        parser.add_argument('--allow-empty', action='store_true', help='Check an empty draft; never marks it training-ready')
        parser.add_argument('--require-reviewed', action='store_true', help='Require reviewed P2 crop/adjudication inputs')
        parser.add_argument('--check-rights', action='store_true', default=True, help='Enabled by default; rights checks cannot be disabled by CLI')
        parser.add_argument('--check-hashes', action='store_true', default=True, help='Enabled by default; media/evidence hashes are streamed')
        parser.add_argument('--group-by', choices=['session', 'site'], default='session')
        parser.add_argument('--no-cross-group', action='store_true', default=True)
        parser.add_argument('--no-cross-clip', action='store_true', default=True)
    args = parser.parse_args(argv)
    action = command
    try:
        if action == 'init':
            result = initialize_dataset(args.dataset_version, args.root)
        elif action == 'freeze':
            result = freeze_dataset(args.root)
        else:
            from .validation import validate_dataset
            result = validate_dataset(args.root, allow_empty=args.allow_empty,
                require_reviewed=args.require_reviewed, check_hashes=True, check_rights=True,
                group_by=args.group_by)
            result['operation'] = action
        exit_code = 0 if result.get('valid') and result.get('operation') != 'freeze_rejected' else 1
    except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        result = {'schema_version': 1, 'valid': False, 'ready_for_training': False,
                  'operation': 'freeze_rejected' if action == 'freeze' else action,
                  'errors': [{'code': 'input_or_lifecycle_error', 'message': str(exc)}]}
        exit_code = 1
    if args.json:
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    else:
        print(f"{action}: {'PASS' if result.get('valid') else 'FAIL'}; state={result.get('dataset_state', 'unknown')}; ready_for_training={result.get('ready_for_training', False)}")
        for issue in result.get('errors', []):
            print(f"ERROR {issue['code']}: {issue['message']}")
        for issue in result.get('warnings', []):
            print(f"WARNING {issue['code']}: {issue['message']}")
        if result.get('message'):
            print(result['message'])
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
