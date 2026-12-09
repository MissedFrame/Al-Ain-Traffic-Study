"""Run and display the local shadow comparison for a sealed recording."""

from collections import Counter
import logging
import math
from threading import Event, Lock, Thread
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from dataset_tools.paths import safe_file
from traffic_api.live_frame_protocol import AnalysisBusy
from traffic_api.prototype_run_controller import PrototypeRunError
from traffic_api.recording_classification import UVH26_PILOT_RECEIPT, _read_pilot
from traffic_api.recording_report import OBSERVED_FACTS_MODE, STUDY_CLASSES
from traffic_api.recording_report_api import _identity, _read_json


log = logging.getLogger(__name__)
_CLASSES = (*STUDY_CLASSES, 'UNKNOWN')
_SCOPE = '/api/prototype/runs/{run_id}/recording-report/shadow'


class RecordingShadowJobs:
    def __init__(self, *, reports, slot, runner, output):
        self.reports, self.slot, self.runner, self.output = reports, slot, runner, output
        self.lock = Lock()
        self.active = None
        self.failed_run = None
        self.stopping = Event()

    def _saved(self, run_id, run):
        directory = self.output / run_id
        if not directory.exists():
            return None
        summary = _read_json(safe_file(directory, 'summary.json'), 1024 * 1024)
        payload, receipt = _read_pilot(self.reports._directory(run_id), UVH26_PILOT_RECEIPT)
        actual = Counter(row['study_class'] for row in payload['rows'])
        production = summary['production_replay']
        shadow_seconds = summary['decode_and_inference_seconds']
        counts = summary['counts']
        if (summary['run_id'] != run_id or summary['source_sha256'] != run['input_sha256']
                or summary['production_receipt_sha256'] != receipt
                or payload['final_status_sha256'] != run['final_status_sha256']
                or summary['track_count'] != len(payload['rows'])
                or counts['production'] != {label: actual[label] for label in _CLASSES}
                or any(type(counts['shadow'][label]) is not int or counts['shadow'][label] < 0 for label in _CLASSES)
                or sum(counts['shadow'][label] for label in _CLASSES) != len(payload['rows'])
                or any(type(value) not in (float, int) or not math.isfinite(value) or value < 0
                       for value in (production['seconds'], shadow_seconds))):
            raise ValueError('Shadow result does not match the sealed production run')
        safe_file(directory, 'tracks.csv')
        return {'state': 'completed', 'counts': counts, 'track_count': summary['track_count'],
                'production_seconds': production['seconds'], 'shadow_seconds': shadow_seconds,
                'production_frames': production['frames'],
                'shadow_frames': summary['first_frames'] + summary['recovery_frames'],
                'recovery_frames': summary['recovery_frames'],
                'production_replay_changes': production['changed_saved_decisions'],
                'gained': summary['production_unknown_shadow_classified'],
                'lost': summary['production_classified_shadow_unknown'],
                'changed': summary['changed_class_when_both']}

    def status(self, run_id):
        run, _ = self.reports._binding(run_id, require_results=True)
        if run.get('recording_pilot_policy') != 'uvh26':
            return {'state': 'unavailable'}
        with self.lock:
            if self.active is not None and self.active[0] == run_id:
                return {'state': 'running'}
            try:
                saved = self._saved(run_id, run)
            except (OSError, TypeError, KeyError, ValueError):
                return {'state': 'unavailable'}
            return saved or {'state': 'failed' if self.failed_run == run_id else 'ready'}

    def start(self, run_id):
        current = self.status(run_id)
        if current['state'] in ('running', 'completed', 'unavailable'):
            return current
        preview = self.reports.preview(run_id, None, None, OBSERVED_FACTS_MODE)
        if preview['automatic_classification'].get('policy_id') != 'uvh26_saved_track_v1':
            raise PrototypeRunError(409, 'recording_shadow_production_missing')
        run, _ = self.reports._binding(run_id, require_results=True)
        with self.lock:
            if self.stopping.is_set():
                raise PrototypeRunError(503, 'recording_shadow_worker_stopping')
            if self.active is not None:
                if self.active[0] == run_id:
                    return {'state': 'running'}
                raise PrototypeRunError(409, 'analysis_busy')
            if (self.output / run_id).exists():
                return self._saved(run_id, run)
            # Use a distinct owner so a report for the same saved run cannot join this lease.
            owner = str(uuid4())
            try:
                self.slot.acquire('file', owner)
            except AnalysisBusy:
                raise PrototypeRunError(409, 'analysis_busy') from None
            worker = Thread(target=self._run, args=(run_id, owner), daemon=True, name='recording-shadow')
            self.active = run_id, worker
            try:
                worker.start()
            except RuntimeError:
                self.active = None
                self.slot.release('file', owner, drained=True, child_exited=True)
                raise
        return {'state': 'running'}

    def _run(self, run_id, owner):
        failed = False
        try:
            self.runner(run_id, self.output / run_id, self.stopping.is_set)
        except Exception:
            log.exception('Shadow comparison failed for %s', run_id)
            failed = True
        finally:
            with self.lock:
                self.failed_run = run_id if failed else None
                self.active = None
                self.slot.release('file', owner, drained=True, child_exited=True)

    def close(self):
        self.stopping.set()
        with self.lock:
            worker = self.active[1] if self.active else None
        if worker is not None:
            worker.join(10)

    def download(self, run_id):
        if self.status(run_id)['state'] != 'completed':
            raise PrototypeRunError(404, 'recording_shadow_result_unavailable')
        return FileResponse(safe_file(self.output / run_id, 'tracks.csv'), media_type='text/csv',
                            filename='uvh26-shadow-tracks.csv')


def create_recording_shadow_router(jobs, require_read, require_control):
    router = APIRouter(prefix=_SCOPE)

    @router.get('', dependencies=[Depends(require_read)])
    async def status(run_id: str):
        return await run_in_threadpool(jobs.status, _identity(run_id))

    @router.post('', status_code=202, dependencies=[Depends(require_control)])
    async def start(run_id: str, request: Request):
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = None
        if not isinstance(body, dict) or body:
            raise PrototypeRunError(422, 'invalid_recording_shadow_request')
        return await run_in_threadpool(jobs.start, _identity(run_id))

    @router.get('/tracks.csv', dependencies=[Depends(require_read)])
    async def download(run_id: str):
        return await run_in_threadpool(jobs.download, _identity(run_id))

    return router
