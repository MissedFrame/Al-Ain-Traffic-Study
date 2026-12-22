"""Explicit local export jobs: one cross-process CPU lease, durable IDs, no reruns."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import shutil
from threading import Event,RLock,Thread
from time import monotonic,sleep
from uuid import uuid4

from dataset_tools.paths import _absolute_path_without_reparse,safe_file
from study_tools.contracts import canonical,digest,validate_study,MAX_BYTES
from study_tools.spool import cancellation_scope,durable_json
from traffic_api.study_store import StudyConflict

ACTIVE={'queued','running'}
JOB_MAX_BYTES=16*1024*1024  # bounded package manifest plus generated download mapping


class PackageLease:
    """OS releases this per-project lock after process death, never a timed lease."""
    def __init__(self,root):self.path=Path(root)/'.package-jobs.lock';self.handle=None
    def acquire(self):
        _absolute_path_without_reparse(self.path.parent)
        if self.path.exists():safe_file(self.path.parent,self.path.name)
        handle=self.path.open('a+b')
        if handle.seek(0,2)==0:handle.write(b'0');handle.flush()
        handle.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:handle.close();return False
        self.handle=handle;return True
    def release(self):
        if self.handle is None:return
        try:
            self.handle.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(self.handle.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(),fcntl.LOCK_UN)
        finally:self.handle.close();self.handle=None


class PackageJobs:
    def __init__(self,store,generate):
        self.store=store;self.generate=generate;self.guard=RLock();self.thread=None;self.cancel=None;self.closing=False
        self.owner_path=store.root/'.package-jobs.owner.json'

    def directory(self,study_id,job_id,create=False):
        self.store.identity(job_id);parent=self.store.directory(study_id)/'jobs'
        if create:parent.mkdir(exist_ok=True)
        elif not parent.exists():raise FileNotFoundError()
        _absolute_path_without_reparse(parent)
        path=parent/job_id
        if create:path.mkdir()
        elif not path.exists():raise FileNotFoundError()
        _absolute_path_without_reparse(path);return path

    def _read(self,path):
        path=safe_file(path.parent,path.name)
        if path.stat().st_size>JOB_MAX_BYTES:raise ValueError('Package job metadata exceeds 16 MiB bound')
        return json.loads(path.read_text('utf-8'))

    def _write(self,path,value):
        _absolute_path_without_reparse(path.parent)
        temporary=path.parent/('.'+uuid4().hex+'.partial')
        try:
            durable_json(temporary,value,limit=JOB_MAX_BYTES)
            deadline=monotonic()+.5
            while True:
                try:
                    os.replace(temporary,path);break
                except PermissionError as error:
                    # An open Windows polling reader can briefly deny replace.
                    # Retry only publication of these same durable bytes.
                    if os.name!='nt' or getattr(error,'winerror',None) not in (5,32,33):raise
                    remaining=deadline-monotonic()
                    if remaining<=0:raise
                    sleep(min(.01,remaining))
                    if monotonic()>=deadline:raise
        finally:temporary.unlink(missing_ok=True)

    def _record(self,study_id,job_id):
        directory=self.directory(study_id,job_id);record=self._read(directory/'job.json')
        if record.get('job_id')!=job_id or record.get('study_id')!=study_id or record.get('state') not in ACTIVE|{'completed','failed','interrupted'}:
            raise ValueError('Package job identity/state integrity mismatch')
        frozen=validate_study(self._read(directory/'study.json'))
        if frozen['study_id']!=study_id or frozen['revision']!=record.get('revision') or digest(frozen)!=record.get('input_sha256'):
            raise StudyConflict('Package job frozen study/revision/input integrity mismatch')
        if record['state']=='completed':
            manifest=record.get('manifest')
            if type(manifest) is not dict or any(manifest.get(key)!=record.get(key) for key in ('study_id','revision','input_sha256','package_id')):
                raise StudyConflict('Completed package job manifest binding mismatch')
        elif record.get('manifest') is not None:raise StudyConflict('Unfinished package job cannot claim a completed manifest')
        return record

    def _save(self,record):
        record['updated_at']=datetime.now(timezone.utc).isoformat()
        self._write(self.directory(record['study_id'],record['job_id'])/'job.json',record)

    def _owner(self):
        try:return self._read(self.owner_path)
        except FileNotFoundError:return {}

    def get(self,study_id,job_id):
        with self.guard:
            record=self._record(study_id,job_id)
            if record['state'] not in ACTIVE:return record
            lease=PackageLease(self.store.root);acquired=lease.acquire()
            try:
                owner=self._owner() if not acquired else {}
                if acquired or (owner and (owner.get('study_id'),owner.get('job_id'))!=(study_id,job_id)):
                    record=self._record(study_id,job_id)
                    if record['state'] in ACTIVE:
                        record.update(state='interrupted',manifest=None,error='Previous worker ended before its result was recorded. Retained artifacts require reconciliation; retry only with a new job ID.')
                        self._save(record)
                return record
            finally:
                if acquired:lease.release()

    @contextmanager
    def synchronous(self):
        """Compatibility route shares global admission with explicitly queued work."""
        lease=PackageLease(self.store.root)
        if not lease.acquire():raise StudyConflict('A package export is already running on this PC; reattach to its job or wait')
        try:
            self._write(self.owner_path,{'study_id':None,'job_id':None,'kind':'synchronous'})
            yield
        finally:lease.release()

    def submit(self,study_id,job_id,expected_revision):
        self.store.identity(job_id)
        if type(expected_revision) is not int or expected_revision<1:raise ValueError('Expected revision must be a positive integer')
        with self.guard:
            try:existing=self._record(study_id,job_id)
            except FileNotFoundError:existing=None
            # Reattach first, even if the current draft has moved to another revision.
            if existing is not None:
                if existing['revision']!=expected_revision:raise StudyConflict('Package job ID already binds to another revision')
                return self.get(study_id,job_id)
            if self.closing:raise StudyConflict('Package worker is shutting down; refresh before retry')
            lease=PackageLease(self.store.root)
            if not lease.acquire():raise StudyConflict('A package export is already running on this PC; reattach to its job or wait')
            directory=None
            try:
                with self.store.locked():
                    document=self.store.read(study_id)
                    if document['revision']!=expected_revision:raise StudyConflict('Study revision changed; refresh before retry')
                    directory=self.directory(study_id,job_id,create=True)
                    durable_json(directory/'study.json',document)
                    at=datetime.now(timezone.utc).isoformat()
                    record={'job_id':job_id,'package_id':job_id,'study_id':study_id,'revision':document['revision'],
                        'input_sha256':digest(document),'state':'queued','created_at':at,'updated_at':at,'manifest':None,'error':None}
                    self._write(self.owner_path,{'study_id':study_id,'job_id':job_id,'kind':'asynchronous'})
                    self._save(record)
                cancel=Event();self.cancel=cancel
                thread=Thread(target=self._run,args=(record,document,lease,cancel),name='study-package-'+job_id,daemon=True)
                self.thread=thread;thread.start()
                return dict(record)
            except BaseException:
                if directory is not None and directory.exists():shutil.rmtree(directory)
                lease.release();raise

    def _run(self,record,document,lease,cancel):
        # Publish terminal state and release admission under the same guard.
        # A polling owner must never return a terminal job while its worker
        # still needs that owner's guard to unlock the package directory.
        record = dict(record)
        failure = None
        try:
            record["state"] = "running"
            self._save(record)
            with cancellation_scope(cancel):
                manifest = self.generate(document, package_id=record["package_id"])
        except BaseException as error:
            failure = error
        with self.guard:
            try:
                if failure is None:
                    record.update(state="completed", manifest=manifest, error=None)
                    try:
                        self._save(record)
                        return
                    except BaseException as error:
                        failure = error
                interrupted = isinstance(failure, InterruptedError)
                message = ("Package export interrupted; retained snapshot evidence is preserved."
                           if interrupted else "Package validation failed: " + str(failure)[:240]
                           if isinstance(failure, ValueError) else
                           "Package export/storage failed. Retained artifacts may require reconciliation.")
                record.update(state="interrupted" if interrupted else "failed", manifest=None, error=message)
                try:
                    self._save(record)
                except (OSError, ValueError):
                    pass  # Next explicit GET detects the released orphan lease.
            finally:
                lease.release()
                self.thread = self.cancel = None

    def close(self,*,cancel=True,timeout=10):
        """Stop admission; cancel=True requests cooperative interruption, False only waits."""
        if type(cancel) is not bool or type(timeout) not in (int,float) or not 0<=timeout<=60:
            raise ValueError('Package shutdown requires a boolean cancellation flag and 0..60 second wait')
        with self.guard:
            self.closing=True;thread=self.thread
            if cancel and self.cancel is not None:self.cancel.set()
        if thread is not None:thread.join(timeout)
        # A still-unwinding daemon retains its OS lease until exit and checks
        # cancellation again before publication. No other process may steal it.
        return {'worker_stopped':thread is None or not thread.is_alive()}
