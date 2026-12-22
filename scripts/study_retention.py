"""Read-only retention preview for Studio logs, retained media and local backups.

Archive review means an operator may consider a verified *additional* copy.
No artifact is eligible for removal. No databases are opened.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time

if __package__ in (None, ''):
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.study_backup import MAGIC, ROOT, BackupError, canonical, plain, require, signature

RUN = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
SHA = r'[0-9a-f]{64}'
GENERATION = r'study-(\d{8}T\d{6}Z)-[0-9a-f]{12}'
LIMIT = 4 * 1024 * 1024
DAY = 86400


def unique_fields(values):
    obj = dict(values)
    require(len(obj) == len(values), 'Duplicate fields in retention metadata.')
    return obj


def metadata(path):
    require(plain(path).st_size <= LIMIT, 'Retention metadata exceeds its safe limit.')
    with path.open('rb') as stream:
        contents = stream.read(LIMIT + 1)
    require(len(contents) <= LIMIT, 'Retention metadata exceeds its safe limit.')
    value = json.loads(contents.decode('utf-8-sig'), object_pairs_hook=unique_fields)
    require(type(value) is dict, 'Invalid retention metadata.')
    return value, hashlib.sha256(contents).hexdigest()


def holds(path):
    fields = {'runs': RUN, 'media_sha256': SHA, 'backups': GENERATION}
    if path is None:
        path = ROOT / 'data/retention-holds.json'
        if not os.path.lexists(path):
            return {k: set() for k in fields}
    record, _ = metadata(canonical(path))
    require(set(record) == {'version', *fields} and type(record['version']) is int
            and record['version'] == 1, 'Invalid retention hold file.')
    for k, pattern in fields.items():
        require(type(record[k]) is list and all(type(s) is str and re.fullmatch(pattern, s)
                                                for s in record[k]), 'Invalid retention hold identifier.')
    return {k: set(record[k]) for k in fields}


def entries(directory):
    if not os.path.lexists(directory):
        return []
    canonical(directory)
    return sorted(directory.iterdir())


def references():
    """Protect explicit study identifiers. Opaque or invalid metadata blocks review."""
    references = set()
    for folder in (ROOT / 'data/studies', ROOT / 'data/studio/data/studies', ROOT / 'data/exports'):
        pending = entries(folder)
        while pending:
            path = pending.pop()
            info = plain(path)
            if stat.S_ISDIR(info.st_mode):
                pending.extend(path.iterdir())
            elif path.suffix.lower() == '.json':
                item, _ = metadata(path)
                references.update(re.findall(RUN + '|' + SHA, json.dumps(item).lower()))
            elif path.name != '.write.lock':
                return None
    return references


def media_usage(studio, run_dirs):
    paths = list(entries(studio / 'media/sha256'))
    paths.extend(d / 'retained-input.mp4' for d in run_dirs if os.path.lexists(d / 'retained-input.mp4'))
    distinct = {}
    logical = 0
    for path in paths:
        info = plain(path)
        require(stat.S_ISREG(info.st_mode), 'Unexpected media entry.')
        logical += info.st_size
        identity = (info.st_dev, info.st_ino) if info.st_ino else str(path)
        distinct[identity] = info.st_size
    total = sum(distinct.values())
    return dict(entries=len(paths), unique_files=len(distinct), logical_bytes=logical,
                distinct_file_bytes=total, bytes_shared_by_hardlinks=logical - total,
                policy='always_protected')


def review_run(directory, hold, refs, cutoff):
    # An incomplete or changing receipt always protects the run.
    rid = directory.name
    if rid in hold['runs']:
        return 'held', 0
    status_path = directory / 'status.json'
    stamp = signature(plain(status_path))
    status, _ = metadata(status_path)
    if status['state'] != 'completed':
        return 'active_failed_or_stopped', 0
    sha = status['input_sha256']
    require(re.fullmatch(SHA, sha) and status['run_id'] == rid and re.fullmatch(RUN, status['session_id']))
    if sha in hold['media_sha256']:
        return 'held', 0
    if refs is None:
        return 'unverified_study_references', 0
    report = ROOT / 'data/studio/data/recording-reports' / rid
    if {rid, sha, status['session_id']} & refs or os.path.lexists(report):
        return 'referenced', 0
    require(all(type(status[field]) is int for field in
                ('journal_pending', 'rejected_frames', 'accepted_frames', 'processed_frames')))
    require(status['drain_state'] == 'drained' and status['journal_pending'] == 0
            and status['rejected_frames'] == 0 and status['accepted_frames'] == status['processed_frames'] > 0
            and status.get('analysis_slot_state') == 'released' and status['error_code'] is None)
    logs = [directory / name for name in ('worker.ndjson', 'worker.ndjson.gz')
            if os.path.lexists(directory / name)]
    require(len(logs) == 1)
    log = plain(logs[0])
    require(stat.S_ISREG(log.st_mode) and log.st_size > 0 and log.st_nlink == 1)
    if max(log.st_mtime, status_path.stat().st_mtime) > cutoff:
        return 'recent', 0
    manifest, digest = metadata(directory / 'manifest.json')
    require(digest == status['run_manifest_sha256'] and manifest['run_id'] == rid
            and manifest['session_id'] == status['session_id'] and manifest['input_sha256'] == sha)
    receipt, digest = metadata(directory / 'retention-manifest.json')
    require(status['retention']['manifest_sha256'] == digest and receipt['run_id'] == rid
            and receipt['input_sha256'] == sha == status['retention']['sha256']
            and receipt['bytes'] == plain(directory / 'retained-input.mp4').st_size > 0)
    completion, _ = metadata(directory / 'recording-completion.json')
    require(completion['run_id'] == rid and completion['review'] == 'ready'
            and completion['classification'] == 'exploratory')
    close, _ = metadata(directory / 'close-receipt.json')
    drain, _ = metadata(directory / 'drain-receipt.json')
    require(close['completed'] is True and drain['state'] == 'drained'
            and type(drain['last_observed_backlog']) is int and drain['last_observed_backlog'] == 0)
    if max(plain(p).st_mtime for p in directory.iterdir()) > cutoff:
        return 'recent', 0
    require(stamp == signature(plain(status_path)))
    return 'archive_review', log.st_size


def review_backups(folder, hold, cutoff, newest):
    # These are header checks only. Full verify and an isolated restore are still required.
    generations, protected = [], Counter()
    for parent in entries(folder):
        match = re.fullmatch(GENERATION, parent.name)
        if not match:
            protected['other_entry'] += 1
            continue
        try:
            created = datetime.strptime(match[1], '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
            require(stat.S_ISDIR(plain(parent).st_mode))
            snapshot = parent / 'snapshot.backup'
            require(list(parent.iterdir()) == [snapshot])
            info = plain(snapshot)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 100)
            with snapshot.open('rb') as src:
                require(src.read(len(MAGIC)) == MAGIC and src.read(1) in (b'P', b'S'))
            generations.append((created.timestamp(), parent.name, info.st_mtime, info.st_size))
        except (OSError, BackupError, ValueError):
            protected['incomplete_or_unknown'] += 1
    review = []
    for slot, (stamp, name, modified, size) in enumerate(sorted(generations, reverse=True)):
        if name in hold['backups'] or hold['runs'] or hold['media_sha256']:
            protected['held_or_may_contain_held_data'] += 1
        elif slot < newest:
            protected['newest'] += 1
        elif max(stamp, modified) > cutoff:
            protected['recent'] += 1
        else:
            review.append(dict(generation=name, bytes=size))
    return dict(archive_review=review, protected=dict(protected), full_verification_required=True)


def plan(*, run_days=90, backup_days=30, keep_backups=2, min_free_gib=20,
         holds_file=None, backup_directory=None):
    require(run_days >= 0 and backup_days >= 0 and keep_backups >= 1
            and math.isfinite(min_free_gib) and min_free_gib >= 0,
            'Age and disk thresholds must be nonnegative. Keep at least one backup.')
    now = time.time()
    hold = holds(holds_file)
    try:
        refs = references()
    except (OSError, ValueError, BackupError, RecursionError):
        refs = None
    studio = ROOT / 'data/studio'
    protected = Counter()
    run_dirs = []
    candidates = []
    for directory in entries(studio / 'runs'):
        info = plain(directory)
        if not stat.S_ISDIR(info.st_mode) or not re.fullmatch(RUN, directory.name):
            protected['other_entry'] += 1
            continue
        run_dirs.append(directory)
        try:
            state, size = review_run(directory, hold, refs, now - DAY * run_days)
        except (OSError, TypeError, ValueError, BackupError, KeyError, RecursionError):
            state = 'unresolved'
        if state == 'archive_review':
            candidates.append(dict(run_id=directory.name, worker_log_bytes=size))
        else:
            protected[state] += 1
    if backup_directory is None:
        backup_directory = ROOT / 'output/local-backups'
    else:
        backup_directory = canonical(backup_directory)
        require(backup_directory.is_relative_to(ROOT / 'output'), 'Choose a local backup folder under output.')
    free = shutil.disk_usage(ROOT).free
    return dict(preview_only=True, bytes_authorized_for_deletion=0,
                disk=dict(free_bytes=free, min_free_gib=min_free_gib,
                          warning=free < min_free_gib * 1024**3),
                policy=dict(run_days=run_days, backup_days=backup_days, keep_backups=keep_backups),
                media=media_usage(studio, run_dirs),
                logs=dict(archive_review=candidates, protected=dict(protected)),
                backups=review_backups(backup_directory, hold, now - DAY * backup_days, keep_backups))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-days', type=int, default=90)
    parser.add_argument('--backup-days', type=int, default=30)
    parser.add_argument('--keep-backups', type=int, default=2)
    parser.add_argument('--min-free-gib', type=float, default=20)
    parser.add_argument('--holds-file', type=Path, help='Defaults to data/retention-holds.json if present')
    parser.add_argument('--backup-directory', type=Path, help='Defaults to output/local-backups')
    try:
        result = plan(**vars(parser.parse_args()))
    except (BackupError, OSError, ValueError, OverflowError, RecursionError):
        print('Retention preview blocked. Check holds, metadata, paths and thresholds. Nothing changed.',
              file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
