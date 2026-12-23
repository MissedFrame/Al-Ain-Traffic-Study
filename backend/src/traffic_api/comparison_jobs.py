"""One local, cancellable comparison job. Never writes to the Studio catalogue."""
from __future__ import annotations

from hashlib import file_digest
import json
from pathlib import Path
import shutil
import subprocess
import threading
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, StrictBool

from .process_job import ProcessJob
from .python_runtime import environment_python, python_command


class Selection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: str
    include_previous: StrictBool = False
    evidence_review: StrictBool = False
    coverage_review: StrictBool = False
    serial_reference: StrictBool = False


def local_file(root, path):
    return (path.is_file() and not path.is_symlink() and path.resolve() == path
            and path.is_relative_to(root))


def sources(root):
    """Accept only complete, local file runs with UVH receipts. Do not accept paths from a request."""
    sources = {}
    for sec in (90, 180):
        demo = root/f'output/vision/road-traffic-demo/road-traffic-demo-first-{sec}-seconds.mp4'
        if local_file(root, demo):
            sources[str(sec)] = dict(label=f'{sec} s demo', seconds=sec, path=demo,
                                      frames={90:2251,180:4501}[sec], demo=True)
    for status in sorted((root/'data/studio/runs').glob('*/status.json')):
        try:
            key = status.parent.name
            if str(UUID(key)) != key or not local_file(root, status):
                continue
            data = json.loads(status.read_bytes())
            media = status.parent/'retained-input.mp4'
            if (data['run_id'] != key or data['state'] != 'completed' or data['drain_state'] != 'drained'
                    or not local_file(root, media) or not 1 < data['processed_frames'] <= 36000):
                continue
            version = {'uvh26_revised_matching':5, 'uvh26_query_aware':4,
                       'uvh26':3}.get(data.get('recording_pilot_policy'))
            receipt = root/f'data/studio/data/recording-reports/{key}/automatic-classification-v{version}.json'
            if not version or not local_file(root, receipt):
                continue
            payload = json.loads(receipt.read_bytes())['payload']
            seconds = (payload['scope']['end_us'] - 1) / 1_000_000
            if (not 3 <= seconds <= 600 or payload['run_id'] != key
                    or payload['input_sha256'] != data['input_sha256']):
                continue
            sources[key] = dict(label=f'Saved run {key[:8]} · {seconds:g} s', seconds=seconds,
                                path=media, frames=data['processed_frames'], run=key,
                                digest=data['input_sha256'], version=version, demo=False)
        except (ValueError, OSError, TypeError, KeyError, AttributeError, OverflowError):
            continue
    return sources


def coverage_sources(available):
    """Bind each demo to its most recent completed revised recording, never a client path."""
    eligible = {k:v for k,v in available.items() if v.get('version') == 5}
    for key, item in available.items():
        if not item['demo'] or not eligible:
            continue
        try:
            with item['path'].open('rb') as media:
                sha = file_digest(media, 'sha256').hexdigest()
            matches = [v for v in eligible.values()
                       if v['digest'] == sha and v['frames'] == item['frames']]
            if matches:
                eligible[key] = max(matches, key=lambda v: (
                    v['path'].with_name('status.json').stat().st_mtime_ns, v['run']))
        except OSError:
            continue
    return eligible


def processing_recording(root):
    for path in (root/'data/studio/runs').glob('*/status.json'):
        if not local_file(root, path):
            continue
        try:
            if json.loads(path.read_bytes())['state'] in ('preparing', 'running', 'stopping', 'draining'):
                return True
        except (ValueError, OSError, TypeError, KeyError):
            continue
    return False


class Comparisons:
    def __init__(self, root, busy, action_lock=None):
        self.root = root.resolve()
        self.base = self.root/'output/vision/profile-comparisons'
        self.busy = busy
        self.lock = action_lock or threading.RLock()
        self.proc = self.owner = self.directory = self.error = None
        self.studio_starts = 0

    def active(self):
        with self.lock:
            self._finish()
            return self.proc is not None

    def begin_studio_start(self):
        with self.lock:
            if self.active():
                return False
            self.studio_starts += 1
            return True

    def end_studio_start(self):
        with self.lock:
            self.studio_starts -= 1

    def _finish(self, cancel=False):
        if not self.proc:
            return
        if not cancel and self.proc.poll() is None:
            return
        if cancel and self.proc.poll() is None:
            self.proc.kill()
            self.error = 'cancelled'
        self.owner.close()
        if self.proc.wait(timeout=10) != 0 and not self.error:
            self.error = 'failed'
        self.proc = self.owner = None

    def close(self):
        with self.lock:
            self._finish(cancel=True)

    def start(self, source, *, include_previous=False, evidence_review=False, coverage_review=False,
              serial_reference=False):
        with self.lock:
            self._finish()
            if self.proc or self.studio_starts or self.busy() or processing_recording(self.root):
                raise HTTPException(409, 'Finish the current comparison or capture first.')
            available = sources(self.root)
            chosen = ['90','180'] if source == 'both' else [source]
            if not all(item in available for item in chosen):
                raise HTTPException(422, 'Select an available demo or a completed UVH recording.')
            if serial_reference and not coverage_review:
                raise HTTPException(422, 'The serial baseline is only available for recording comparisons.')
            if coverage_review:
                if include_previous or evidence_review:
                    raise HTTPException(422, 'Choose only one recording comparison profile.')
                if not set(chosen).issubset(coverage_sources(available)):
                    raise HTTPException(422, 'Process this recording with revised UVH-26 matching first.')
            if self.base.resolve() != self.base:
                raise HTTPException(409, 'Comparison output must be local to this checkout.')
            runs = 3 if include_previous else 2
            if shutil.disk_usage(self.root).free < 512*1024**2 + sum(available[k]['seconds'] for k in chosen)*runs*1_000_000:
                raise HTTPException(409, 'Free additional disk space before starting a comparison.')
            key = str(uuid4())
            folder = self.base/key
            folder.mkdir(parents=True, exist_ok=False)
            runner = 'compare-recording-coverage.py' if coverage_review else 'compare-vehicle-profiles.py'
            args = [str(self.root/'scripts'/runner), key, source]
            if serial_reference:
                args.append('--serial-reference')
            if include_previous:
                args.append('--include-previous')
            if evidence_review:
                args.append('--evidence-review')
            cmd = python_command(environment_python(self.root/'backend/.venv'), args)
            with (folder/'run.log').open('xb') as log:
                proc = subprocess.Popen(cmd, cwd=self.root, stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=subprocess.STDOUT, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            try:
                self.owner = ProcessJob(proc)
            except BaseException:
                proc.kill()
                proc.wait()
                raise
            self.proc, self.directory, self.error = proc, folder, None
            return {'id':key}

    def status(self):
        with self.lock:
            self._finish()
            current = self.directory
            # A restart must never reattach to or advertise a dead process.
            if current is None and self.base.is_dir() and self.base.resolve() == self.base:
                saved = [p for p in self.base.glob('*/result.json') if local_file(self.root, p)]
                if saved:
                    current = max(saved,key=lambda p:p.stat().st_mtime_ns).parent
            result = {'state':'idle'}
            if current:
                complete = current/'result.json'
                path = complete if not self.proc and not self.error else current/'progress.json'
                if local_file(self.root, path):
                    try:
                        data = json.loads(path.read_bytes())
                        result = data if isinstance(data, dict) else {}
                    except (OSError, ValueError):
                        result = {}
                result['state'] = ('running' if self.proc else self.error or
                                   ('complete' if result.get('complete') else 'failed'))
                result['id'] = current.name
            return result

    def router(self, local, control):
        router = APIRouter(prefix='/api/profile-comparison', dependencies=[Depends(local)])

        @router.get('')
        def status(response:Response):
            response.headers['Cache-Control']='no-store'
            return self.status()

        @router.get('/sources')
        def options(response:Response):
            response.headers['Cache-Control']='no-store'
            available = sources(self.root)
            eligible = coverage_sources(available)
            return [dict(id=k, label=s['label'], seconds=s['seconds'],
                         **({'coverage_eligible':True} if k in eligible else {}))
                    for k,s in available.items()]

        @router.post('', dependencies=[Depends(control)], status_code=202)
        def start(request:Selection):
            return self.start(request.source, include_previous=request.include_previous,
                              evidence_review=request.evidence_review, coverage_review=request.coverage_review,
                              serial_reference=request.serial_reference)

        @router.post('/{job_id}/stop', dependencies=[Depends(control)])
        def stop(job_id:UUID):
            with self.lock:
                if not self.directory or self.directory.name != str(job_id):
                    raise HTTPException(409,'This comparison is no longer active.')
                self._finish(cancel=True)
            return self.status()

        @router.get('/{job_id}/download')
        def download(job_id:UUID):
            folder = self.base/str(job_id)
            file = folder/'evidence.zip'
            if not local_file(self.root, file) or not local_file(self.root, folder/'result.json'):
                raise HTTPException(404,'No completed comparison for that job.')
            return FileResponse(file, media_type='application/zip', filename=f'comparison-{job_id}.zip',
                                headers={'Cache-Control':'no-store'})
        return router
