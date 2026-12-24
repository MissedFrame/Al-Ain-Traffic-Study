"""Owner-only jobs for immutable CPU recording reports and geometry replays."""

import csv
import hashlib
from io import TextIOWrapper
from itertools import zip_longest
import json
import logging
import mimetypes
import os
import re
import shutil
from threading import Event, RLock, Thread
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from dataset_tools.paths import _absolute_path_without_reparse, safe_file
from study_tools.contracts import digest
from study_tools.prototype_reports import prototype_cell_encode
from traffic_api.live_frame_protocol import AnalysisBusy
from traffic_api.prototype_run_api import _payload
from traffic_api.prototype_run_controller import PrototypeRunController, PrototypeRunError, _atomic
from traffic_api.recording_classification import classification_snapshot
from traffic_api.recording_measurements import _digest as _geometry_digest
from traffic_api.recording_measurements import measure_recording, validate_measurement_config
from traffic_api.recording_report import (COVERAGE_COLUMNS, EVENT_COLUMNS, OBSERVED_FACTS_MODE,
    ObservedRecordingFacts, RecordingReportError, recording_facts, write_recording_package)
from traffic_api.reporting_schemes import reporting_schemes
from traffic_api.study_package_jobs import PackageLease


log = logging.getLogger(__name__)
ACTIVE = frozenset(('queued', 'running'))
TERMINAL = frozenset(('completed', 'failed', 'interrupted'))
SAFE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
SHA256 = re.compile(r'[0-9a-f]{64}')
MAX_FILE_BYTES = 256 * 1024 * 1024
_SOURCE_DIGESTS = ('geometry_sha256', 'trajectory_sha256', 'raw_log_sha256')
_SOURCE_TABLES = (('measurement_events.csv', 'events', EVENT_COLUMNS),
                  ('measurement_coverage.csv', 'coverage', COVERAGE_COLUMNS))
_RESULT_FIELDS = ('results_sha256', 'automatic_classification', 'automatic_classification_receipt_sha256')


def _identity(value):
    try:
        if type(value) is str and str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise PrototypeRunError(422, 'invalid_recording_report_identity')


def _range(start, end):
    if (start is None) != (end is None):
        raise PrototypeRunError(422, 'invalid_recording_report_range')
    if start is not None and (type(start) is not int or not 0 <= start < 10**12):
        raise PrototypeRunError(422, 'invalid_recording_report_range')
    if end is not None and (type(end) is not int or not 0 < end < 10**12):
        raise PrototypeRunError(422, 'invalid_recording_report_range')
    if start is not None and end is not None and start >= end:
        raise PrototypeRunError(422, 'invalid_recording_report_range')
    return start, end


def _query(request):
    values = dict(request.query_params.multi_items())
    if (len(values) != len(request.query_params.multi_items())
            or set(values) - {'start_us', 'end_us', 'facts_mode'}):
        raise PrototypeRunError(422, 'invalid_recording_report_range')
    mode = _facts_mode(values)
    if any(not re.fullmatch(r'[0-9]{1,12}', value)
           for key, value in values.items() if key != 'facts_mode'):
        raise PrototypeRunError(422, 'invalid_recording_report_range')
    start, end = _range(*(int(values[key]) if key in values else None for key in ('start_us', 'end_us')))
    return start, end, mode


def _facts_mode(values):
    mode = values.get('facts_mode')
    if 'facts_mode' in values and mode != OBSERVED_FACTS_MODE:
        raise PrototypeRunError(422, 'invalid_recording_report_facts_mode')
    return mode


def _read_json(path, max_bytes):
    with path.open('rb') as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError('Recording report metadata exceeds its bound')
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError('Recording report metadata must be an object')
    return value


def _read_request(directory, job):
    request = _read_json(safe_file(directory, 'request.json'), 32 * 1024)
    if digest(request) != job.get('request_sha256'):
        raise ValueError('Recording report request receipt changed')
    if request.get('facts_mode') != job.get('facts_mode'):
        raise ValueError('Recording report facts mode changed')
    if ('expected_results_sha256' in request) != ('expected_results_sha256' in job):
        raise ValueError('Recording report Results intent changed')
    if 'expected_results_sha256' in request:
        expected = request['expected_results_sha256']
        if (request.get('facts_mode') != OBSERVED_FACTS_MODE or not isinstance(expected, str)
                or not SHA256.fullmatch(expected) or expected != job['expected_results_sha256']
                or request.get('expected_facts_sha256') != job.get('expected_facts_sha256')):
            raise ValueError('Recording report Results intent changed')
    if 'source_job_id' in request:
        intent = {key: value for key, value in request.items()
                  if key not in ('source_measurement_proof', 'source_manifest_sha256')}
        intent['measurements'] = None
        if job.get('source_job_id') != request['source_job_id'] or digest(intent) != job.get('request_intent_sha256'):
            raise ValueError('Recording report refresh receipt changed')
    return request


def _read_manifest(directory, job):
    entries = [item for item in job['files'] if item['name'] == 'manifest.json']
    if len(entries) != 1:
        raise ValueError('Recording report lacks a unique manifest')
    with safe_file(directory / 'files', 'manifest.json').open('rb') as stream:
        data = stream.read(128 * 1024 + 1)
    if (len(data) > 128 * 1024 or len(data) != entries[0]['bytes']
            or hashlib.sha256(data).hexdigest() != entries[0]['sha256']):
        raise ValueError('Recording report manifest changed')
    return json.loads(data), entries[0]['sha256']


def _results_digest(facts_sha, classification, receipt_sha):
    return digest({'schema_version': 1, 'facts_sha256': facts_sha,
                   'automatic_classification': classification,
                   'automatic_classification_receipt_sha256': receipt_sha})


def _preview_reporting_schemes(classification, summary):
    try:
        schemes = reporting_schemes(classification)
        if schemes is not None and schemes['total'] != summary['motor_vehicle_tracks']:
            raise ValueError('Client class columns do not cover the motor-vehicle tracks')
    except ValueError:
        raise PrototypeRunError(409, 'recording_report_reporting_classes_conflict') from None
    return schemes


def _validate_result_manifest(job, manifest):
    provenance, scope = manifest['provenance'], manifest['scope']
    if (manifest['schema_version'] != 1 or manifest['report_type'] != 'recording_analysis'
            or manifest['field_accepted'] is not False
            or provenance['run_id'] != job['run_id']
            or provenance['final_status_sha256'] != job['run_status_sha256']
            or provenance['facts_mode'] != job['facts_mode']
            or provenance['facts_sha256'] != job['expected_facts_sha256']
            or provenance['observed_facts_sha256'] != job['observed_facts_sha256']
            or manifest['summary'] != job['summary']
            or (scope['start_us'], scope['end_us']) != (job['start_us'], job['end_us'])
            or any(provenance[key] != job[key] for key in _RESULT_FIELDS)
            or job['results_sha256'] != job['expected_results_sha256']
            or job['results_sha256'] != _results_digest(job['expected_facts_sha256'],
                job['automatic_classification'], job['automatic_classification_receipt_sha256'])):
        raise ValueError('Recording report Results manifest binding changed')


def _measurement_manifest(directory, job, run):
    manifest, manifest_sha = _read_manifest(directory, job)
    provenance, scope = manifest['provenance'], manifest['scope']
    source, summary = provenance['measurement_source'], manifest['measurement_summary']
    if (manifest['schema_version'] != 1 or manifest['report_type'] != 'recording_analysis'
            or manifest['field_accepted'] is not False or provenance['session_id'] != run['session_id']
            or any(provenance[key] != run[key] or source[key] != run[key]
                   for key in ('run_id', 'run_manifest_sha256', 'input_sha256'))
            or source['final_status_sha256'] != run['final_status_sha256']
            or scope['start_us'] != job['start_us'] or scope['end_us'] != job['end_us']
            or scope['start_us'] != source['selected_start_us']
            or scope['end_us'] != source['selected_end_us']
            or provenance.get('facts_mode') != job.get('facts_mode')
            or provenance.get('observed_facts_sha256') != job.get('observed_facts_sha256')
            or summary != job['measurement_summary'] or not SHA256.fullmatch(source['geometry_sha256'])):
        raise ValueError('Measurement report binding changed')
    return manifest, manifest_sha


def _same_measurement_scope(start, end, scope):
    if start is None:
        return scope['whole'] is True
    return (start, end) == (scope['start_us'], scope['end_us'])


def _source_table_receipts(manifest, job):
    receipts = {}
    for name, _, _ in _SOURCE_TABLES:
        published = [item for item in manifest['files'] if item['name'] == name]
        recorded = [item for item in job['files'] if item['name'] == name]
        if (len(published) != 1 or published != recorded
                or type(published[0]['bytes']) is not int or not 0 < published[0]['bytes'] <= MAX_FILE_BYTES
                or not SHA256.fullmatch(published[0]['sha256'])):
            raise ValueError('Missing or invalid source measurement table receipt')
        receipts[name] = published[0]
    return receipts


def _verify_source_tables(reuse, measurement, cancel):
    if (any(measurement['source'][key] != value for key, value in reuse['proof'].items())
            or measurement['summaries'] != reuse['summary']):
        raise ValueError('Replayed signal differs from the published measurement')
    for name, key, columns in _SOURCE_TABLES:
        receipt = reuse['tables'][name]
        indices = [index for index, column in enumerate(columns) if column != 'study_class']
        with safe_file(reuse['directory'] / 'files', name).open('rb') as handle:
            before = os.fstat(handle.fileno())
            if before.st_size != receipt['bytes']:
                raise ValueError('Source measurement table size changed')
            hasher = hashlib.sha256()
            while data := handle.read(64 * 1024):
                if cancel.is_set():
                    raise InterruptedError
                hasher.update(data)
            if hasher.hexdigest() != receipt['sha256']:
                raise ValueError('Source measurement table bytes changed')
            handle.seek(0)
            with TextIOWrapper(handle, encoding='utf-8-sig', newline='') as text:
                rows = csv.reader(text, strict=True)
                if tuple(next(rows, ())) != columns:
                    raise ValueError('Source measurement table columns changed')
                for saved, replayed in zip_longest(rows, measurement[key]):
                    if cancel.is_set():
                        raise InterruptedError
                    if (saved is None or replayed is None or len(saved) != len(columns)
                            or any(saved[index] != str(prototype_cell_encode(replayed.get(columns[index])))
                                   for index in indices)):
                        raise ValueError('Replayed values differ from the published measurement')
                after = os.fstat(handle.fileno())
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise ValueError('Source measurement table changed during verification')


class RecordingReportJobs:
    def __init__(self, *, project_root, controller, session_factory):
        self.controller = controller
        self.session_factory = session_factory
        self.root = project_root / 'data' / 'recording-reports'
        self.lease_root = project_root / 'data' / 'studies'
        self.lock = RLock()
        self.slot = getattr(controller, '_analysis_slot', None)
        self.observed = ObservedRecordingFacts()
        self.active = None
        self.closing = False

    def _directory(self, run_id, job_id=None, *, create=False):
        parent = self.root / _identity(run_id)
        if create:
            for entry in (self.root, parent):
                _absolute_path_without_reparse(entry.parent)
                entry.mkdir(exist_ok=True)
                _absolute_path_without_reparse(entry)
        path = parent if job_id is None else parent / _identity(job_id)
        if not path.exists():
            raise FileNotFoundError
        return _absolute_path_without_reparse(path)

    def _read_job(self, run_id, job_id):
        directory = self._directory(run_id, job_id)
        job = _read_json(safe_file(directory, 'job.json'), 128 * 1024)
        if (job.get('run_id') != run_id or job.get('job_id') != job_id
                or job.get('state') not in ACTIVE | TERMINAL):
            raise ValueError('Report job receipt identity changed')
        _read_request(directory, job)
        if job['state'] == 'completed' and 'expected_results_sha256' in job:
            try:
                manifest, _ = _read_manifest(directory, job)
            except OSError as error:
                raise ValueError('Recording report Results manifest unavailable') from error
            _validate_result_manifest(job, manifest)
            if manifest['files'] != [item for item in job['files'] if item['name'] != 'manifest.json']:
                raise ValueError('Recording report Results file receipts changed')
        return directory, job

    def _view(self, directory, job):
        if job['state'] not in ACTIVE:
            return job
        if self.active and self.active[0] == (job['run_id'], job['job_id']):
            return job
        lease = PackageLease(self.lease_root)
        if not lease.acquire():
            return job
        try:
            job.update(state='interrupted', stage=None, error='recording_report_interrupted', files=[])
            _atomic(directory / 'job.json', job)
            return job
        finally:
            lease.release()

    def get(self, run_id, job_id):
        with self.lock:
            try:
                return self._view(*self._read_job(run_id, job_id))
            except FileNotFoundError:
                raise PrototypeRunError(404, 'recording_report_job_not_found') from None
            except (ValueError, TypeError, KeyError, OSError, RecursionError):
                raise PrototypeRunError(409, 'recording_report_job_integrity_conflict') from None

    def list(self, run_id):
        with self.lock:
            try:
                parent = self._directory(run_id)
            except FileNotFoundError:
                return []
            jobs = []
            for path in parent.iterdir():
                if not path.is_dir() or not re.fullmatch(r'[0-9a-f-]{36}', path.name):
                    continue
                try:
                    jobs.append(self._view(*self._read_job(run_id, path.name)))
                except (ValueError, TypeError, KeyError, OSError, RecursionError):
                    continue
            return sorted(jobs, key=lambda item: item['created_at'], reverse=True)[:40]

    def _binding(self, run_id, *, require_results=False):
        run = self.controller.resolve_recording_report(run_id)
        if require_results and isinstance(self.controller, PrototypeRunController):
            self.controller.require_recording_results_ready(run_id)
        recording = self.controller.recording_imports.get(run['input_id'])
        if recording is None or recording.input_sha256 != run['input_sha256']:
            raise PrototypeRunError(409, 'recording_report_media_binding_changed')
        return run, recording.label

    def _facts(self, run, start, end, mode, *, include_reference=False, cancelled=None):
        options = {'start_us': start, 'end_us': end}
        if include_reference:
            options['include_reference'] = True
        if mode == OBSERVED_FACTS_MODE:
            def observe(rows, scope, last_frame):
                parent = self._directory(run['run_id'], create=True)
                bound_run = {**run, 'durable_session_closed': True, 'durable_last_frame_id': last_frame}
                return self.observed.select(self.controller.private_root / 'runs' / run['run_id'],
                    parent / 'trajectory-cache', bound_run, rows, scope, cancelled=cancelled)
            options['observe'] = observe
        return recording_facts(self.session_factory, run, **options)

    def prepare_recording(self, run_id, *, cancelled=None, prepare_review=None, pilot_runner=None):
        """Prepare a sealed recording's playback and optional local pilot without an export job."""
        run, _ = self._binding(run_id)
        facts = self._facts(run, None, None, OBSERVED_FACTS_MODE, include_reference=True, cancelled=cancelled)
        if prepare_review is not None:
            prepare_review(run_id)
        directory = self._directory(run_id)
        classification, _ = classification_snapshot(directory, run, facts)
        if (classification['state'] == 'exploratory' or pilot_runner is None
                or not facts['summary']['motor_vehicle_tracks'] or (cancelled and cancelled())):
            return classification['state']
        receipt = safe_file(directory / 'observed-facts-v1', 'receipt.json')
        projection_id = _read_json(receipt, 16 * 1024)['binding']['projection_id']
        if not SHA256.fullmatch(projection_id):
            raise ValueError('Invalid recording playback projection identity')
        trajectory = safe_file(directory / 'trajectory-cache', projection_id + '.ndjson')
        run_directory = _absolute_path_without_reparse(self.controller.private_root / 'runs' / run_id)
        try:
            pilot_runner(run_directory, trajectory, facts, cancelled)
        except Exception:
            # An immutable receipt can already exist if the child succeeded before
            # cleanup failed or another attempt won exclusive publication.
            classification, _ = classification_snapshot(directory, run, facts)
            if classification['state'] != 'exploratory':
                raise
            log.warning('Recording pilot reported an error after publishing a verified result for %s',
                        run_id, exc_info=True)
            return classification['state']
        return classification_snapshot(directory, run, facts)[0]['state']

    def preview(self, run_id, start, end, mode=None):
        run, label = self._binding(run_id, require_results=True)
        try:
            facts = self._facts(run, start, end, mode)
        except RecordingReportError as error:
            if error.code == 'recording_report_observed_facts_unavailable':
                raise PrototypeRunError(409, error.code) from None
            raise PrototypeRunError(422, 'invalid_recording_report_range_or_facts') from None
        except ValueError:
            raise PrototypeRunError(422, 'invalid_recording_report_range_or_facts') from None
        result = {'run_id': run_id, 'source_label': label, 'scope': facts['scope'],
                  'summary': facts['summary'], 'facts_sha256': facts['facts_sha256'], 'jobs': self.list(run_id)}
        if mode == OBSERVED_FACTS_MODE:
            results = self._results(run, facts)
            result.update(facts_mode=mode, observed_facts_sha256=facts['observed_facts_sha256'],
                          intervals=facts['intervals'], results_sha256=results['results_sha256'],
                          automatic_classification=results['automatic_classification'])
            schemes = _preview_reporting_schemes(results['automatic_classification'], facts['summary'])
            if schemes is not None:
                result['reporting_schemes'] = schemes
        return result

    def _results(self, run, facts):
        classification, receipt_sha = classification_snapshot(self.root / run['run_id'], run, facts)
        return {'results_sha256': _results_digest(facts['facts_sha256'], classification, receipt_sha),
                'automatic_classification': classification, 'automatic_classification_receipt_sha256': receipt_sha}

    def saved_measurements(self, run_id):
        """Return only the actual, frozen measurement summaries for this run."""
        run, _ = self._binding(run_id)
        identity = {key: run[key] for key in ('run_id', 'run_manifest_sha256', 'input_sha256')}
        measurements = []
        unverified_jobs = 0
        with self.lock:
            try:
                parent = self._directory(run_id)
            except FileNotFoundError:
                return {**identity, 'measurements': [], 'unverified_jobs': 0}
            for path in parent.iterdir():
                if not path.is_dir() or not re.fullmatch(r'[0-9a-f-]{36}', path.name):
                    continue
                try:
                    directory, job = self._read_job(run_id, path.name)
                except FileNotFoundError:
                    continue  # A still-unpublished job directory has no receipt.
                except (ValueError, TypeError, KeyError, OSError, RecursionError):
                    unverified_jobs += 1
                    continue
                try:
                    if job['state'] != 'completed' or job.get('measurement') is not True:
                        continue
                    manifest, _ = _measurement_manifest(directory, job, run)
                    provenance, scope = manifest['provenance'], manifest['scope']
                    source, summary = provenance['measurement_source'], manifest['measurement_summary']
                    measurements.append({'job_id': job['job_id'], 'start_us': scope['start_us'],
                                         'end_us': scope['end_us'], 'created_at': job['created_at'],
                                         'whole': scope['whole'], 'measurement_summary': summary,
                                         'geometry_sha256': source['geometry_sha256'], 'field_accepted': False})
                except (ValueError, TypeError, KeyError, OSError, RecursionError):
                    unverified_jobs += 1
        measurements.sort(key=lambda item: item['created_at'], reverse=True)
        return {**identity, 'measurements': measurements[:20], 'unverified_jobs': unverified_jobs}

    def _source_configuration(self, run, source_id, start, end):
        try:
            directory, job = self._read_job(run['run_id'], source_id)
        except FileNotFoundError:
            raise PrototypeRunError(404, 'recording_report_source_job_not_found') from None
        except (ValueError, TypeError, KeyError, OSError, RecursionError):
            raise PrototypeRunError(409, 'recording_report_source_integrity_conflict') from None
        if job['state'] != 'completed' or job.get('measurement') is not True:
            raise PrototypeRunError(409, 'recording_report_source_job_unavailable')
        try:
            manifest, manifest_sha = _measurement_manifest(directory, job, run)
            request = _read_request(directory, job)
            provenance, scope = manifest['provenance'], manifest['scope']
            source = provenance['measurement_source']
            config = validate_measurement_config(request['measurements'])
            proof = {key: source[key] for key in _SOURCE_DIGESTS}
            proof['geometry_policy_version'] = source['geometry_policy_version']
            saved_start, saved_end = _range(request['start_us'], request['end_us'])
            previous_source = ({'job_id': request['source_job_id'], 'manifest_sha256': request['source_manifest_sha256']}
                               if 'source_job_id' in request else None)
            if (not any(config.values())
                    or _geometry_digest(config) != proof['geometry_sha256']
                    or _geometry_digest(request['measurements']) != proof['geometry_sha256']
                    or _geometry_digest(provenance['measurement_config']) != proof['geometry_sha256']
                    or any(not SHA256.fullmatch(proof[key]) for key in _SOURCE_DIGESTS)
                    or type(proof['geometry_policy_version']) is not int or proof['geometry_policy_version'] < 1
                    or source['field_accepted'] is not False
                    or source['last_elapsed_us'] != scope['observed_end_us']
                    or type(scope['whole']) is not bool
                    or scope['whole'] != (scope['start_us'] == 0 and scope['end_us'] == scope['observed_end_us'] + 1)
                    or not _same_measurement_scope(saved_start, saved_end, scope)
                    or job['run_status_sha256'] != provenance['final_status_sha256']
                    or provenance['final_status_sha256'] != run['final_status_sha256']
                    or job['expected_facts_sha256'] != provenance['facts_sha256']
                    or request['expected_facts_sha256'] != provenance['facts_sha256']
                    or request.get('source_measurement_proof', proof) != proof
                    or provenance.get('refresh_source') != previous_source):
                raise ValueError('Published measurement disagrees with its request or source')
            tables = _source_table_receipts(manifest, job)
        except (ValueError, TypeError, KeyError, OSError, RecursionError):
            raise PrototypeRunError(409, 'recording_report_source_integrity_conflict') from None
        if not _same_measurement_scope(start, end, scope):
            raise PrototypeRunError(409, 'recording_report_source_scope_conflict')
        return config, {'proof': proof, 'tables': tables, 'directory': directory,
                        'summary': manifest['measurement_summary'],
                        'lineage': {'job_id': source_id, 'manifest_sha256': manifest_sha}}

    def submit(self, run_id, payload):
        required = {'operation_id', 'start_us', 'end_us', 'measurements', 'expected_facts_sha256'}
        if not required <= set(payload) <= required | {'source_job_id', 'facts_mode', 'expected_results_sha256'}:
            raise PrototypeRunError(422, 'invalid_recording_report_request')
        mode = _facts_mode(payload)
        expected_results = payload.get('expected_results_sha256')
        if ('expected_results_sha256' in payload and (mode != OBSERVED_FACTS_MODE
                or not isinstance(expected_results, str) or not SHA256.fullmatch(expected_results))):
            raise PrototypeRunError(422, 'invalid_recording_report_results')
        job_id = _identity(payload['operation_id'])
        expected = payload['expected_facts_sha256']
        if not isinstance(expected, str) or not SHA256.fullmatch(expected):
            raise PrototypeRunError(422, 'invalid_recording_report_preview')
        start, end = _range(payload['start_us'], payload['end_us'])
        source_config = payload['measurements']
        source_id = None
        if 'source_job_id' in payload:
            try:
                source_id = _identity(payload['source_job_id'])
            except PrototypeRunError:
                raise PrototypeRunError(422, 'invalid_recording_report_source') from None
            if source_config is not None or source_id == job_id:
                raise PrototypeRunError(422, 'invalid_recording_report_source')
        config = None
        if source_config is not None:
            try:
                config = validate_measurement_config(source_config)
                if not (config['lines'] or config['turns'] or config['speeds']):
                    raise ValueError('Set up at least one measurement')
            except (ValueError, TypeError, KeyError):
                raise PrototypeRunError(422, 'invalid_recording_measurement_geometry') from None
        request = {'start_us': start, 'end_us': end, 'measurements': config, 'expected_facts_sha256': expected}
        if mode is not None:
            request['facts_mode'] = mode
        if expected_results is not None:
            request['expected_results_sha256'] = expected_results
        if source_id is not None:
            request['source_job_id'] = source_id
        intent_sha = digest(request)
        with self.lock:
            try:
                directory, existing = self._read_job(run_id, job_id)
            except FileNotFoundError:
                existing = None
            except (ValueError, TypeError, KeyError, OSError, RecursionError):
                raise PrototypeRunError(409, 'recording_report_job_integrity_conflict') from None
            if existing:
                if existing.get('request_intent_sha256', existing['request_sha256']) != intent_sha:
                    raise PrototypeRunError(409, 'recording_report_operation_conflict')
                return self._view(directory, existing)
            if self.closing:
                raise PrototypeRunError(503, 'recording_report_worker_stopping')
            run, label = self._binding(run_id, require_results=True)
            reuse = None
            if source_id is not None:
                config, reuse = self._source_configuration(run, source_id, start, end)
                request.update(measurements=config, source_measurement_proof=reuse['proof'],
                               source_manifest_sha256=reuse['lineage']['manifest_sha256'])
            lease = PackageLease(self.lease_root)
            if not lease.acquire():
                raise PrototypeRunError(409, 'recording_report_worker_busy')
            slot_held = False
            directory = None
            created = False
            try:
                if config is not None and self.slot is not None:
                    try:
                        self.slot.acquire('file', job_id)
                    except AnalysisBusy:
                        raise PrototypeRunError(409, 'analysis_busy') from None
                    slot_held = True
                parent = self._directory(run_id, create=True)
                directory = parent / job_id
                try:
                    directory.mkdir()
                except FileExistsError:
                    raise PrototypeRunError(409, 'recording_report_incomplete_operation') from None
                created = True
                job = {'job_id': job_id, 'run_id': run_id, 'state': 'queued', 'stage': 'freeze_tracks',
                       'created_at': datetime.now(timezone.utc).isoformat(), 'start_us': start,
                       'end_us': end, 'files': [], 'error': None, 'measurement': config is not None,
                       'request_sha256': digest(request), 'run_status_sha256': run['final_status_sha256'],
                       'expected_facts_sha256': expected}
                if mode is not None:
                    job['facts_mode'] = mode
                if expected_results is not None:
                    job['expected_results_sha256'] = expected_results
                if source_id is not None:
                    job.update(source_job_id=source_id, request_intent_sha256=intent_sha)
                _atomic(directory / 'request.json', request)
                _atomic(directory / 'job.json', job)
                cancel = Event()
                thread = Thread(target=self._run, args=(directory, dict(job), run, label, config, reuse, lease, slot_held,
                                                       cancel),
                                daemon=True, name='recording-report-' + job_id[:8])
                self.active = ((run_id, job_id), thread, cancel)
                thread.start()
                return job
            except BaseException:
                self.active = None
                try:
                    if created:
                        for name in ('request.json', 'job.json'):
                            (directory / name).unlink(missing_ok=True)
                        directory.rmdir()
                finally:
                    try:
                        if slot_held:
                            self.slot.release('file', job_id, drained=True, child_exited=True)
                    finally:
                        lease.release()
                raise

    def _stage(self, directory, job, **fields):
        with self.lock:
            job.update(fields)
            _atomic(directory / 'job.json', job)

    def _run(self, directory, job, run, label, config, reuse, lease, slot_held, cancel):
        staging = directory / '.files'
        try:
            self._stage(directory, job, state='running')
            current = self.controller.resolve_recording_report(run['run_id'])
            if current['final_status_sha256'] != run['final_status_sha256']:
                raise PrototypeRunError(409, 'recording_report_run_binding_changed')
            facts = self._facts(run, job['start_us'], job['end_us'], job.get('facts_mode'),
                                include_reference=config is not None, cancelled=cancel.is_set)
            if facts['facts_sha256'] != job['expected_facts_sha256']:
                raise PrototypeRunError(409, 'recording_report_preview_changed')
            scope = facts['scope']
            metadata = {}
            if 'observed_facts_sha256' in facts:
                metadata['observed_facts_sha256'] = facts['observed_facts_sha256']
            if 'expected_results_sha256' in job:
                results = self._results(run, facts)
                if results['results_sha256'] != job['expected_results_sha256']:
                    raise PrototypeRunError(409, 'recording_report_results_changed')
                facts.update(results)
                metadata.update(results)
            self._stage(directory, job, start_us=scope['start_us'], end_us=scope['end_us'],
                        summary=facts['summary'], **metadata)
            measurement = None
            if config is not None:
                self._stage(directory, job, stage='replay_trajectories')
                run = {**run, 'durable_last_frame_id': facts['summary']['last_frame_id'],
                       'durable_session_closed': True}
                parent = _absolute_path_without_reparse(self.controller.private_root / 'runs' / run['run_id'])
                cache = directory.parent / 'trajectory-cache'
                cache.mkdir(exist_ok=True)
                _absolute_path_without_reparse(cache)
                measurement = measure_recording(parent, cache, run, facts.pop('reference_tracks'), config,
                                                start_us=scope['start_us'], end_us=scope['end_us'], cancelled=cancel.is_set)
                if reuse is not None:
                    try:
                        _verify_source_tables(reuse, measurement, cancel)
                    except InterruptedError:
                        raise
                    except (ValueError, TypeError, KeyError, OSError, csv.Error):
                        raise PrototypeRunError(409, 'recording_report_source_integrity_conflict') from None
            if cancel.is_set():
                raise InterruptedError
            self._stage(directory, job, stage='write_package')
            # Preserve headroom for live capture and the durable journal.
            # The staging directory is never published if either check fails.
            if shutil.disk_usage(directory).free < 2 * 1024**3:
                raise PrototypeRunError(507, 'recording_report_low_disk')
            staging.mkdir()
            provenance = {'refresh_source': reuse['lineage']} if reuse is not None else {}
            manifest = write_recording_package(staging, facts, source_label=label, run=run, measurement=measurement,
                                               **provenance)
            if 'expected_results_sha256' in job:
                _validate_result_manifest(job, manifest)
            with safe_file(staging, 'manifest.json').open('rb') as handle:
                inventory = {'name': 'manifest.json', 'bytes': os.fstat(handle.fileno()).st_size,
                             'sha256': hashlib.file_digest(handle, 'sha256').hexdigest()}
            files = [*manifest['files'], inventory]
            if any(type(item['bytes']) is not int or not 0 < item['bytes'] <= MAX_FILE_BYTES for item in files):
                raise PrototypeRunError(413, 'recording_report_artifact_too_large')
            if cancel.is_set():
                raise InterruptedError
            if shutil.disk_usage(directory).free < 2 * 1024**3:
                raise PrototypeRunError(507, 'recording_report_low_disk')
            staging.rename(directory / 'files')
            self._stage(directory, job, state='completed', stage=None, files=files,
                        measurement_summary=measurement['summaries'] if measurement is not None else None)
        except Exception as error:
            if isinstance(error, InterruptedError):
                state, code = 'interrupted', 'recording_report_interrupted'
            elif isinstance(error, PrototypeRunError):
                state, code = 'failed', error.code
            elif isinstance(error, RecordingReportError) and error.code == 'recording_report_observed_facts_unavailable':
                state, code = 'failed', error.code
            elif isinstance(error, ValueError):
                state = 'failed'
                code = ('recording_trajectory_validation_failed' if job.get('stage') == 'replay_trajectories'
                        else 'recording_report_range_or_facts_invalid')
                log.warning('Recording report %s failed at %s: %s', job['job_id'], job.get('stage'), error)
            else:
                state, code = 'failed', 'recording_report_generation_failed'
                log.exception('Recording report %s failed', job['job_id'])
            try:
                self._stage(directory, job, state=state, stage=None, error=code, files=[])
            except OSError:
                log.exception('Cannot record failed report state')
        finally:
            if staging.is_dir():
                shutil.rmtree(staging, ignore_errors=True)
            with self.lock:
                try:
                    if slot_held:
                        self.slot.release('file', job['job_id'], drained=True, child_exited=True)
                finally:
                    lease.release()
                    self.active = None

    def download(self, run_id, job_id, name):
        if not SAFE_NAME.fullmatch(name):
            raise PrototypeRunError(404, 'recording_report_artifact_not_found')
        job = self.get(run_id, job_id)
        artifact = next((item for item in job['files'] if item.get('name') == name), None)
        if job['state'] != 'completed' or artifact is None:
            raise PrototypeRunError(404, 'recording_report_artifact_not_found')
        handle = None
        try:
            directory = self._directory(run_id, job_id)
            path = safe_file(directory / 'files', name)
            handle = path.open('rb')
            before = os.fstat(handle.fileno())
            if (not 0 < artifact['bytes'] <= MAX_FILE_BYTES
                    or before.st_size != artifact['bytes']
                    or hashlib.file_digest(handle, 'sha256').hexdigest() != artifact['sha256']):
                raise ValueError('Artifact bytes changed')
            after = os.fstat(handle.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError('Artifact bytes changed during verification')
            handle.seek(0)
        except (OSError, ValueError):
            if handle is not None:
                handle.close()
            raise PrototypeRunError(409, 'recording_report_artifact_integrity_conflict') from None

        def chunks():
            try:
                remaining = artifact['bytes']
                while remaining > 0:
                    data = handle.read(min(remaining, 64 * 1024))
                    if not data:
                        raise OSError('Recording report changed during download')
                    remaining -= len(data)
                    yield data
            finally:
                handle.close()

        content_type = 'text/csv' if name.endswith('.csv') else mimetypes.guess_type(name)[0]
        return StreamingResponse(chunks(), media_type=content_type or 'application/octet-stream',
            background=BackgroundTask(handle.close),
            headers={'Content-Length': str(artifact['bytes']), 'Content-Disposition': f'attachment; filename="{name}"',
                     'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})

    def close(self):
        with self.lock:
            self.closing = True
            active = self.active
            if active:
                active[2].set()
        if active:
            active[1].join(timeout=10)
        return {'worker_stopped': not active or not active[1].is_alive()}


def create_recording_report_router(*, jobs, require_read, require_control):
    router = APIRouter(prefix='/api/prototype/runs/{run_id}/recording-report')

    @router.get('', dependencies=[Depends(require_read)])
    async def preview(run_id: str, request: Request):
        start, end, mode = _query(request)
        return await run_in_threadpool(jobs.preview, _identity(run_id), start, end, mode)

    @router.get('/measurements', dependencies=[Depends(require_read)])
    async def saved_measurements(run_id: str):
        return await run_in_threadpool(jobs.saved_measurements, _identity(run_id))

    @router.post('/jobs', status_code=202, dependencies=[Depends(require_control)])
    async def submit(run_id: str, request: Request):
        return {'job': await run_in_threadpool(jobs.submit, _identity(run_id), await _payload(request))}

    @router.get('/jobs/{job_id}', dependencies=[Depends(require_read)])
    async def fetch(run_id: str, job_id: str):
        return {'job': await run_in_threadpool(jobs.get, _identity(run_id), _identity(job_id))}

    @router.get('/jobs/{job_id}/files/{name}', dependencies=[Depends(require_read)])
    async def download(run_id: str, job_id: str, name: str):
        return await run_in_threadpool(jobs.download, _identity(run_id), _identity(job_id), name)

    return router
