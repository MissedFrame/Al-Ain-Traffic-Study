"""Revision-checked local draft metadata, separate from authoritative PostgreSQL."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import hashlib
import shutil
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import UUID, uuid4

from dataset_tools.paths import _absolute_path_without_reparse, safe_file
from study_tools.contracts import MAX_BYTES, canonical, validate_study


class StudyConflict(ValueError):
    pass


class StudyStore:
    def __init__(self, project_root):
        self.project_root = _absolute_path_without_reparse(Path(project_root))
        self.root = self.project_root / 'data' / 'studies'
        self.root.mkdir(parents=True, exist_ok=True)
        _absolute_path_without_reparse(self.root)
        self.lock = RLock()

    @staticmethod
    def identity(study_id):
        try:
            if str(UUID(study_id)) != study_id:
                raise ValueError()
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError('Study ID must be a canonical UUID') from exc
        return study_id

    def directory(self, study_id, *, create=False):
        path = self.root / self.identity(study_id)
        if create:
            path.mkdir(exist_ok=True)
        if not path.is_dir():
            raise FileNotFoundError('Study not found')
        return _absolute_path_without_reparse(path)

    @contextmanager
    def locked(self):
        # OS advisory lock also excludes a second local API process. Locks release
        # when the owning process exits; no stale lock-file deletion is needed.
        with self.lock:
            lock_path = self.root / '.write.lock'
            if lock_path.exists():
                safe_file(self.root, '.write.lock')
            with lock_path.open('a+b') as handle:
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b'0'); handle.flush()
                handle.seek(0)
                try:
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise StudyConflict('Another study write is in progress; refresh before retry') from exc
                try:
                    yield
                finally:
                    handle.seek(0)
                    if os.name == 'nt':
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def read(self, study_id):
        directory = self.directory(study_id)
        path = safe_file(directory, 'study.json')
        if path.stat().st_size > MAX_BYTES:
            raise ValueError('Stored study exceeds metadata limit')
        with path.open('r', encoding='utf-8') as handle:
            document = json.load(handle, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))
        document = validate_study(document)
        if document['study_id'] != study_id:
            raise ValueError('Stored study identity mismatch')
        return document

    def list(self):
        result = []
        for directory in sorted(self.root.iterdir()):
            if not directory.is_dir():
                continue
            self.identity(directory.name)
            if not (directory/'study.json').exists():
                continue
            if len(result) >= 100 or sum(len(canonical(row)) for row in result)>16*1024*1024:
                raise ValueError('Study listing exceeds bounded response; select individual studies')
            result.append(self.read(directory.name))
        return result

    def create(self, document):
        document = validate_study(document)
        if document['revision'] != 1:
            raise ValueError('A new study must start at revision 1')
        with self.locked():
            directory = self.directory(document['study_id'], create=True)
            target = directory / 'study.json'
            temporary = directory / ('.' + uuid4().hex + '.tmp')
            try:
                if target.exists():
                    raise FileExistsError()
                with temporary.open('xb') as handle:
                    handle.write(canonical(document)); handle.flush(); os.fsync(handle.fileno())
                temporary.rename(target)
            except FileExistsError as exc:
                raise StudyConflict('Study already exists; refresh before retry') from exc
            finally:
                temporary.unlink(missing_ok=True)
        return document

    def update(self, study_id, document, expected_revision):
        document = validate_study(document)
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError('Expected revision must be a positive integer')
        if document['study_id'] != study_id or document['revision'] != expected_revision:
            raise StudyConflict('Study identity or revision changed; refresh before retry')
        with self.locked():
            current = self.read(study_id)
            if current['revision'] != expected_revision:
                raise StudyConflict('Study revision changed; refresh before retry')
            document['revision'] = expected_revision + 1
            directory = self.directory(study_id)
            temporary = directory / ('.' + uuid4().hex + '.tmp')
            try:
                with temporary.open('xb') as handle:
                    handle.write(canonical(document)); handle.flush(); os.fsync(handle.fileno())
                os.replace(temporary, directory / 'study.json')
            finally:
                temporary.unlink(missing_ok=True)
        return document

    def rehearse_recovery(self, study_id):
        """Stream copy/restore/readback of draft/latest package, never live/PG restore.

        Explicit technical bounds: 1 TiB of source bytes and 10,002 files, plus
        disk preflight for both complete copies. These are not host RTO/RPO claims.
        """
        from study_tools.spool import file_hash, disk_preflight, durable_json, CHUNK
        with self.locked():
            document=self.read(study_id);directory=self.directory(study_id)
            recovery=directory/'recovery';recovery.mkdir(exist_ok=True)
            _absolute_path_without_reparse(recovery)
            rehearsal_id=str(uuid4());run=recovery/('.'+rehearsal_id+'.partial')
            files=[('study.json',safe_file(directory,'study.json'),None)]
            package_root=directory/'packages'
            if package_root.is_dir():
                _absolute_path_without_reparse(package_root)
                # Constant-memory selection, including many historical packages.
                package=None;newest=-1
                for candidate in package_root.iterdir():
                    if candidate.is_dir() and (candidate/'manifest.json').is_file():
                        _absolute_path_without_reparse(candidate)
                        if candidate.stat().st_mtime_ns>newest:package=candidate;newest=candidate.stat().st_mtime_ns
                if package is not None:
                    manifest_path=safe_file(package,'manifest.json')
                    if manifest_path.stat().st_size>MAX_BYTES:raise ValueError('Package manifest exceeds metadata bound')
                    manifest=json.loads(manifest_path.read_text('utf-8'))
                    if type(manifest.get('files')) is not list or len(manifest['files'])>10000:
                        raise ValueError('Recovery package exceeds 10000-file technical bound')
                    files.append(('manifest.json',manifest_path,None));names=set()
                    for row in manifest['files']:
                        name=row['name']
                        if type(name) is not str or '/' in name or '\\' in name or name in names:
                            raise ValueError('Recovery artifact name conflict')
                        names.add(name);source=safe_file(package,name)
                        if type(row.get('bytes')) is not int or source.stat().st_size!=row['bytes']:
                            raise ValueError('Cannot rehearse recovery of a modified package')
                        files.append(('package-'+name,source,row['sha256']))
            total=sum(source.stat().st_size for _,source,_ in files)
            if total>1024**4:raise ValueError('Recovery exceeds 1 TiB source-byte technical bound')
            disk_preflight(recovery,2*total+MAX_BYTES)
            run.mkdir();backup=run/'backup';restored=run/'restored';backup.mkdir();restored.mkdir()
            def copy_checked(source,target,expected=None):
                hashed=hashlib.sha256();count=0
                with source.open('rb') as incoming,target.open('xb') as outgoing:
                    for chunk in iter(lambda:incoming.read(CHUNK),b''):
                        disk_preflight(run);outgoing.write(chunk);hashed.update(chunk);count+=len(chunk)
                    outgoing.flush();os.fsync(outgoing.fileno())
                value=hashed.hexdigest()
                if expected is not None and value!=expected:raise ValueError('Recovery source/copy integrity mismatch')
                if count!=source.stat().st_size:raise ValueError('Recovery source changed while copying')
                return value,count
            try:
                fingerprints=[]
                for name,source,expected in files:
                    source_hash,size=copy_checked(source,backup/name,expected)
                    backup_hash,backup_size=copy_checked(backup/name,restored/name,source_hash)
                    if backup_size!=size or backup_hash!=source_hash or file_hash(restored/name)!=source_hash:
                        raise ValueError('Recovery readback hash mismatch')
                    fingerprints.append({'name':name,'sha256':source_hash,'bytes':size})
                readback=validate_study(json.loads((restored/'study.json').read_text('utf-8')))
                if canonical(document)!=canonical(readback):raise ValueError('Recovered draft differs from its source revision')
                result={'state':'passed','rehearsal_id':rehearsal_id,'study_id':study_id,
                    'revision':document['revision'],'checked_at':datetime.now(timezone.utc).isoformat(),
                    'files':fingerprints,'scope':'same_disk_draft_and_latest_package_copy_restore_hash_readback',
                    'technical_bounds':{'source_bytes':1024**4,'package_files':10000},
                    'postgres_restored':False,'source_media_restored':False,'host_recovery_accepted':False}
                durable_json(run/'result.json',result)
                os.rename(run,recovery/rehearsal_id)
                return result
            except BaseException:
                if run.exists():shutil.rmtree(run)
                raise

    def recovery_status(self, study_id):
        directory = self.directory(study_id)/'recovery'
        if not directory.exists():
            return {'state':'not_executed'}
        _absolute_path_without_reparse(directory)
        results = []
        for path in directory.iterdir():
            if path.is_dir() and (path/'result.json').is_file():
                result = safe_file(path,'result.json')
                if result.stat().st_size>MAX_BYTES:
                    raise ValueError('Recovery result exceeds metadata bound')
                results.append(json.loads(result.read_text('utf-8')))
            if len(results)>100:
                raise ValueError('Recovery history exceeds bounded listing')
        if not results:
            return {'state':'not_executed'}
        latest = max(results,key=lambda row:row['checked_at'])
        current = self.read(study_id)
        return {**latest,'matches_current_revision':latest['revision']==current['revision']}
