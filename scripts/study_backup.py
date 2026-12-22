# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["pynacl>=1.6.1,<2"]
# ///
"""Verified offline snapshots of the bundled Live and Studio installations.

No source file is ever opened for writing. Restores always use a new directory.
The default archive is an authenticated libsodium stream. The explicit local
rehearsal mode only protects against accidental corruption.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
CLUSTERS = ('data/postgres', 'data/studio/postgres')
PG_CONTROL = ROOT / '.toolchain/postgresql/pgsql/bin/pg_controldata.exe'
BLOCK = 1024 * 1024
MAGIC = b'AATS-RECOVERY-1\n'
PRIVATE = 'Use an existing private directory outside the checkout or under output.'
NO_LINKS = 'Refusing a redirected or unsafe path.'
BAD = 'Snapshot failed validation. Check the key, format and integrity.'
CHANGED = 'Source changed during backup. Stop all writers and retry.'
MEDIA = re.compile(r'data/studio/media/sha256/([0-9a-f]{64})\.mp4')
RETAINED = re.compile(r'data/studio/runs/[0-9a-f-]{36}/retained-input\.mp4')


class BackupError(Exception):
    """Safe to print without exposing credentials or source file names."""


def require(ok, message=BAD):
    if not ok:
        raise BackupError(message)


def plain(path):
    info = path.lstat()
    require(not stat.S_ISLNK(info.st_mode)
            and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)), NO_LINKS)
    return info


def canonical(path):
    path = Path(path).absolute()
    require('..' not in path.parts and path.resolve(strict=True) == path, NO_LINKS)
    for item in (*reversed(path.parents), path):
        plain(item)
    return path


def safe_name(value):
    require(type(value) is str and 0 < len(value) <= 32767, NO_LINKS)
    for part in value.split('/'):
        require(part and not part.endswith(('.', ' ')) and not PureWindowsPath(part).is_reserved()
                and not re.search(r'[\0-\x1f<>:"\\|?*]', part), NO_LINKS)
    return value


def output_directory(directory, local=False):
    directory = canonical(directory)
    require(directory.is_dir(), PRIVATE)
    in_output = directory.is_relative_to(ROOT / 'output')
    require(in_output or (not local and not directory.is_relative_to(ROOT)), PRIVATE)
    return directory


def fresh(path):
    path = Path(path).absolute()
    canonical(path.parent)
    safe_name(path.name)
    require(not os.path.lexists(path), 'Destination already exists. Choose a fresh path.')
    return path


def private(path):
    """Restrict a newly created empty directory or key before adding content."""
    if os.name != 'nt':
        path.chmod(0o700 if path.is_dir() else 0o600)
        return
    system = Path(os.environ['SystemRoot']) / 'System32'
    flags = dict(check=True, capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    owner = subprocess.run([system / 'whoami.exe', '/user', '/fo', 'csv', '/nh'], **flags)
    identity = re.search(rb'"(S-1-[0-9-]+)"\s*$', owner.stdout)
    require(identity, 'Cannot identify the current account for private permissions.')
    rights = ':(OI)(CI)F' if path.is_dir() else ':F'
    subprocess.run([system / 'icacls.exe', path, '/inheritance:r', '/grant:r',
                    '*' + identity[1].decode('ascii') + rights], **flags)


def private_directory(path):
    path.mkdir(mode=0o700)
    canonical(path)
    private(path)


def key_file(path, *, generate=False):
    location = fresh(path) if generate else canonical(path)
    require(not location.is_relative_to(ROOT), 'Keep the key outside the checkout.')
    if generate:
        with location.open('xb') as stream:
            private(location)
            stream.write(os.urandom(32))
            sync(stream)
        return
    require(location.is_file() and location.stat().st_nlink == 1, 'Expected one private key file.')
    with location.open('rb') as stream:
        key = stream.read(33)
    require(len(key) == 32, 'Expected a 32-byte binary backup key.')
    return key


def sync(stream):
    stream.flush()
    os.fsync(stream.fileno())


def clusters(root):
    controls = {}
    for relative in CLUSTERS:
        location = canonical(root / relative)
        require(not os.path.lexists(location / 'postmaster.pid'),
                'Stop both PostgreSQL servers cleanly before taking a snapshot.')
        require(canonical(location / 'PG_VERSION').read_bytes().strip() == b'18',
                'Both bundled PostgreSQL 18 clusters are required.')
        canonical(location / 'global/pg_control')
        result = subprocess.run([PG_CONTROL, '-D', location], timeout=20, capture_output=True,
                                env=dict(os.environ, LC_ALL='C', LANG='C'),
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        require(result.returncode == 0 and not result.stderr, 'PostgreSQL control check failed.')
        fields = dict(line.split(b':', 1) for line in result.stdout.splitlines() if b':' in line)
        require(fields.get(b'Database cluster state', b'').strip() == b'shut down',
                'Both clusters must report a clean shutdown. No files have been repaired.')
        system_id = fields.get(b'Database system identifier', b'').strip()
        require(system_id.isdigit(), 'Missing PostgreSQL cluster identity.')
        controls[relative] = system_id.decode('ascii')
    require(len(set(controls.values())) == 2, 'Expected two distinct PostgreSQL clusters.')
    return controls


def signature(info):
    # On Windows fstat and lstat may disagree on legacy ctime semantics.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode


def inventory(root):
    """Include empty PG directories, SQLite sidecars, private configs and model receipts."""
    items = {}

    def walk(path):
        info = plain(path)
        name = safe_name(path.relative_to(root).as_posix())
        items[name] = signature(info)
        if stat.S_ISDIR(info.st_mode):
            for entry in path.iterdir():
                if name != '.toolchain' or entry.suffix.lower() == '.json':
                    walk(entry)

    for name in ('.env', 'config', 'models', 'data', '.toolchain'):
        walk(root / name)
    require('data/studio/database.json' in items, 'Review Studio database configuration is missing.')
    return dict(sorted(items.items()))


def exact(stream, size):
    value = stream.read(size)
    require(len(value) == size)
    return value


class Records:
    """One ordered record per metadata item or data block, ending in a whole-stream digest."""
    def __init__(self, stream, key, writing):
        self.stream = stream
        self.checksum = hashlib.sha256()
        self.crypto = None
        header = MAGIC + (b'S' if key else b'P')
        if writing:
            stream.write(header)
        else:
            require(exact(stream, len(header)) == header)
        if key:
            try:
                from nacl.bindings import crypto_secretstream as ss
            except ImportError:
                raise BackupError('Run the locked backup script with uv to load PyNaCl.') from None
            self.crypto = ss
            self.state = ss.crypto_secretstream_xchacha20poly1305_state()
            if writing:
                stream.write(ss.crypto_secretstream_xchacha20poly1305_init_push(self.state, key))
            else:
                nonce = exact(stream, ss.crypto_secretstream_xchacha20poly1305_HEADERBYTES)
                ss.crypto_secretstream_xchacha20poly1305_init_pull(self.state, nonce, key)

    def write(self, data, *, final=False):
        require(0 < len(data) <= BLOCK)
        if self.crypto:
            ss = self.crypto
            tag = ss.crypto_secretstream_xchacha20poly1305_TAG_FINAL if final else 0
            data = ss.crypto_secretstream_xchacha20poly1305_push(self.state, data, tag=tag)
        packet = len(data).to_bytes(4) + data
        if not final:
            self.checksum.update(packet)
        self.stream.write(packet)

    def write_json(self, value):
        self.write(json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))

    def read(self, *, final=False):
        prefix = exact(self.stream, 4)
        count = int.from_bytes(prefix)
        require(0 < count <= BLOCK + 17)
        data = exact(self.stream, count)
        if not final:
            self.checksum.update(prefix)
            self.checksum.update(data)
        if self.crypto:
            ss = self.crypto
            try:
                data, tag = ss.crypto_secretstream_xchacha20poly1305_pull(self.state, data)
            except Exception:
                raise BackupError(BAD) from None
            require(tag == (ss.crypto_secretstream_xchacha20poly1305_TAG_FINAL if final else 0))
        return data

    def read_json(self):
        value = json.loads(self.read())
        require(type(value) is dict)
        return value


def archive(stream, key, items, controls, created):
    records = Records(stream, key, True)
    records.write_json(dict(created=created, entries=len(items), clusters=controls))
    media = {}
    for name, expected in items.items():
        path = ROOT / name
        info = plain(path)
        require(signature(info) == expected, CHANGED)
        if stat.S_ISDIR(info.st_mode):
            records.write_json(dict(name=name, kind='directory'))
            continue
        identity = info.st_dev, info.st_ino
        if RETAINED.fullmatch(name) and info.st_ino and identity in media:
            records.write_json(dict(name=name, kind='link', source=media[identity]))
            continue
        records.write_json(dict(name=name, kind='file', size=info.st_size, modified=info.st_mtime_ns))
        digest = hashlib.sha256()
        with path.open('rb') as source:
            require(signature(os.fstat(source.fileno())) == expected, CHANGED)
            while block := source.read(BLOCK):
                digest.update(block)
                records.write(block)
            require(signature(os.fstat(source.fileno())) == expected, CHANGED)
        if match := MEDIA.fullmatch(name):
            require(match[1] == digest.hexdigest(), 'The shared recording digest is invalid.')
            media[identity] = name
        records.write(digest.digest())
    records.write(records.checksum.digest(), final=True)
    sync(stream)


def transfer(snapshot, key, target=None, compare=None):
    """Verify independently. During restore, also read back every created file."""
    names = set()
    media = set()
    directories = {''}
    sqlite_files = []
    total = files = links = 0
    with snapshot.open('rb') as stream:
        snapshot_size = os.fstat(stream.fileno()).st_size
        records = Records(stream, key, False)
        metadata = records.read_json()
        count = metadata['entries']
        require(type(count) is int and 0 < count <= snapshot_size // 4)
        require(set(metadata['clusters']) == set(CLUSTERS))
        stamp = metadata['created']
        require(type(stamp) is str and datetime.fromisoformat(stamp).tzinfo is not None)
        for _ in range(count):
            entry = records.read_json()
            name = safe_name(entry['name'])
            parent, _, leaf = name.rpartition('/')
            require(name.casefold() not in names and parent in directories)
            require(name.split('/')[0] in ('data', 'config', 'models', '.env', '.toolchain'))
            require(parent != '.toolchain' or leaf.lower().endswith('.json'))
            kind = entry['kind']
            if not parent:
                require(kind == ('file' if name == '.env' else 'directory'))
            names.add(name.casefold())
            path = target / name if target else None
            if kind == 'directory':
                directories.add(name)
                if path:
                    path.mkdir(mode=0o700)
                continue
            files += 1
            if kind == 'link':
                source = entry['source']
                require(RETAINED.fullmatch(name) and source in media)
                if path:
                    os.link(target / source, path)
                    require(path.samefile(target / source))
                links += 1
                continue
            require(kind == 'file')
            size, modified = entry['size'], entry['modified']
            require(type(size) is int and 0 <= size <= snapshot_size and type(modified) is int)
            total += size
            digest = hashlib.sha256()
            out = path.open('xb') if path else None
            try:
                while size:
                    block = records.read()
                    require(len(block) == min(size, BLOCK))
                    size -= len(block)
                    digest.update(block)
                    if out:
                        out.write(block)
                require(records.read() == digest.digest())
                if out:
                    sync(out)
            finally:
                if out:
                    out.close()
            if path:
                os.utime(path, ns=(modified, modified))
                if path.suffix.lower() in ('.sqlite', '.sqlite3'):
                    sqlite_files.append(path)
            if path or compare:
                with (path or compare / name).open('rb') as check:
                    require(hashlib.file_digest(check, 'sha256').digest() == digest.digest(),
                            CHANGED if compare else 'Restored file failed readback.')
            if match := MEDIA.fullmatch(name):
                require(match[1] == digest.hexdigest())
                media.add(name)
                if path:
                    path.chmod(stat.S_IREAD)
        require(records.read(final=True) == records.checksum.digest() and stream.read(1) == b'')
        require({'data', 'config', 'models', '.toolchain'} <= directories and '.env' in names
                and 'data/studio/database.json' in names)
        for cluster in CLUSTERS:
            require({cluster + '/pg_version', cluster + '/global/pg_control'} <= names
                    and cluster + '/postmaster.pid' not in names)
    if target:
        require(clusters(target) == metadata['clusters'], 'Restored cluster identity mismatch.')
    result = dict(verified=True, encrypted=bool(key), created=stamp, files=files, media_links=links,
                  bytes=total, digest=records.checksum.hexdigest(), snapshot=str(snapshot))
    if target:
        result.update(check_journals(sqlite_files, target))
    return result


def check_journals(paths, target):
    """Let SQLite recover sidecars only on disposable copies of restored files."""
    pending = unsealed = 0
    for path in paths:
        with tempfile.TemporaryDirectory(dir=target) as folder:
            copy = Path(folder) / path.name
            shutil.copyfile(path, copy)
            for suffix in ('-wal', '-journal'):
                sidecar = Path(str(path) + suffix)
                if sidecar.is_file():
                    shutil.copyfile(sidecar, Path(str(copy) + suffix))
            with closing(sqlite3.connect(copy)) as db:
                db.execute('PRAGMA trusted_schema=OFF')
                require(db.execute('PRAGMA quick_check(1)').fetchone() == ('ok',),
                        'SQLite integrity check failed on the isolated restore.')
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                if 'track_outbox' in tables:
                    pending += db.execute('SELECT count(*) FROM track_outbox').fetchone()[0]
                if 'live_uvh_lifecycle' in tables:
                    unsealed += db.execute('SELECT count(*) FROM live_uvh_lifecycle WHERE terminal IS NULL').fetchone()[0]
    return dict(sqlite_checked=len(paths), pending_outbox=pending, unsealed_uvh=unsealed)


def ensure_space(path, needed):
    # On the recorder drive keep the same free-space reserve as TrackWriter's warning.
    reserve = 2 * 1024**3 if path.stat().st_dev == ROOT.stat().st_dev else 64 * 1024**2
    require(shutil.disk_usage(path).free >= needed + reserve,
            'Insufficient space for recovery data and safety margin.')


def create(destination, key):
    # The VS Code entry point also works when output/ has not yet been created.
    # Never recurse blindly through a junction or change an existing directory's ACL.
    if not key and Path(destination).absolute() == ROOT / 'output/local-backups':
        output = canonical(ROOT) / 'output'
        if not os.path.lexists(output):
            output.mkdir(mode=0o700)
        destination = canonical(output) / 'local-backups'
        if not os.path.lexists(destination):
            private_directory(destination)
    destination = output_directory(destination, local=not key)
    controls = clusters(ROOT)
    items = inventory(ROOT)
    ensure_space(destination, sum(s[2] for s in items.values()) + 1024 * len(items))
    now = datetime.now(timezone.utc)
    folder = destination / ('study-' + now.strftime('%Y%m%dT%H%M%SZ-') + uuid4().hex[:12])
    private_directory(folder)
    partial = folder / 'snapshot.partial'
    with partial.open('xb') as stream:
        archive(stream, key, items, controls, now.isoformat())
    response = transfer(partial, key, compare=ROOT)
    require(inventory(ROOT) == items and clusters(ROOT) == controls, CHANGED)
    final = fresh(folder / 'snapshot.backup')
    partial.rename(final)
    return dict(response, snapshot=str(final))


def restore(snapshot, target, key):
    target = fresh(target)
    output_directory(target.parent, local=not key)
    require(not target.is_relative_to(snapshot.parent),
            'Select a separate restore directory.')
    checked = transfer(snapshot, key)
    ensure_space(target.parent, checked['bytes'] + checked['files'] * 4096)
    staging = target.parent / ('restore-' + uuid4().hex[:12] + '.partial')
    private_directory(staging)
    result = transfer(snapshot, key, target=staging)
    require(result['digest'] == checked['digest'])
    staging.rename(fresh(target))
    return dict(result, target=str(target))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    generator = commands.add_parser('keygen', help='Create a new private key outside the checkout')
    generator.add_argument('--key-file', type=Path, required=True)
    for action in ('create', 'verify', 'restore'):
        command = commands.add_parser(action)
        if action == 'create':
            command.add_argument('--destination', type=Path, required=True)
            mode = command.add_mutually_exclusive_group(required=True)
            mode.add_argument('--local-only', action='store_true',
                              help='Unencrypted rehearsal only, under output/')
            mode.add_argument('--key-file', type=Path)
        else:
            command.add_argument('--snapshot', type=Path, required=True)
            command.add_argument('--key-file', type=Path)
        if action == 'restore':
            command.add_argument('--target', type=Path, required=True)
    args = parser.parse_args()
    started = time.monotonic()
    try:
        if args.command == 'keygen':
            key_file(args.key_file, generate=True)
            result = dict(created=True)
        else:
            key = key_file(args.key_file) if args.key_file else None
            if args.command == 'create':
                if key:
                    require(not args.key_file.absolute().is_relative_to(canonical(args.destination)),
                            'Store the key separately from the backup destination.')
                result = create(args.destination, key)
            else:
                snapshot = canonical(args.snapshot)
                require(snapshot.is_file() and snapshot.suffix == '.backup', BAD)
                if not key:
                    output_directory(snapshot.parent, local=True)
                result = transfer(snapshot, key) if args.command == 'verify' else restore(snapshot, args.target, key)
        print(json.dumps(dict(result, elapsed_seconds=round(time.monotonic() - started, 3))))
        return 0
    except BackupError as exc:
        message = str(exc)
    except Exception as exc:
        # Never serialize exception arguments, subprocess output, paths or secrets.
        message = f'Recovery operation failed ({type(exc).__name__}). Check paths, space and permissions.'
    print(json.dumps(dict(error=message, command=args.command)), file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
