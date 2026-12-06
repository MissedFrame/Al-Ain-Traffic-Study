"""Review Studio: actual file admission, ASGI media and summary boundary.

Temporary retained bytes are synthetic, not a playable MP4. Aggregate session
results are inert: these tests prove scoping/transaction/DTO behavior, not PG
join correctness, native persistence, browser playback or human review.
"""
import asyncio
from contextlib import nullcontext
from copy import deepcopy
from email.utils import formatdate
import hashlib
import io
import json
from pathlib import Path
from threading import Lock, RLock
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request
from traffic_api.prototype_run_api import RecordingResponse, create_prototype_run_router
from traffic_api.prototype_run_controller import OwnedRecording, PrototypeRunController, PrototypeRunError


RUN = str(UUID(int=1001))
CAMERA = str(UUID(int=1002))
SESSION = str(UUID(int=1003))
DATA = b'SYNTHETIC owned recording bytes ONLY; not playable media.'
SHA = hashlib.sha256(DATA).hexdigest()


def save(path, value):
    path.write_text(json.dumps(value, sort_keys=True), encoding='utf-8')
    return hashlib.sha256(path.read_bytes()).hexdigest()


class RetainedFixture:
    def __init__(self, root):
        self.root = root.resolve()
        self.directory = self.root / 'runs' / RUN
        self.directory.mkdir(parents=True)
        self.path = self.directory / 'retained-input.mp4'
        self.path.write_bytes(DATA)
        self.manifest = dict(run_id=RUN, session_id=SESSION, camera_id=CAMERA,
            input_id='synthetic-owned', input_sha256=SHA, model_id='synthetic-model',
            model_sha256='b'*64, config_sha256='c'*64, origin='2026-11-17T08:00:00Z', origin_kind='test')
        self.retention = dict(schema_version=1, run_id=RUN, input_id='synthetic-owned',
            input_sha256=SHA, bytes=len(DATA), retained_file='retained-input.mp4',
            mode='retained_input_copy', origin=self.manifest['origin'], origin_kind='test')
        self.status = dict(self.manifest, state='completed', drain_state='drained', journal_pending=0,
            run_manifest_sha256=save(self.directory/'manifest.json', self.manifest),
            retention=dict(mode='retained_input_copy', bytes=len(DATA), sha256=SHA,
                manifest_sha256=save(self.directory/'retention-manifest.json', self.retention)))
        self.write_status()
        self.controller = PrototypeRunController.__new__(PrototypeRunController)
        self.controller.private_root = self.root
        self.controller._runs = self.root/'runs'
        self.controller._lock = RLock()
        self.controller._recording_verification_lock = Lock()
        self.controller._recording_verified_tag = None
        self.controller._sessions = lambda: (_ for _ in ()).throw(AssertionError('No SQL is permitted'))

    def write_status(self):
        save(self.directory/'status.json', self.status)

    def write_retention(self):
        self.status['retention']['manifest_sha256'] = save(self.directory/'retention-manifest.json', self.retention)
        self.write_status()


class OwnedRecordingAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='review-studio-inert-')
        self.addCleanup(self.temporary.cleanup)
        self.f = RetainedFixture(Path(self.temporary.name))

    def error(self, code, status=409):
        with self.assertRaises(PrototypeRunError) as caught:
            self.f.controller.open_recording(RUN)
        self.assertEqual((caught.exception.code, caught.exception.status_code), (code, status))

    def test_verified_open_handle_is_rewound_and_streaming_never_reopens_path(self):
        original = Path.open
        opened = []
        def track(path, *args, **kwargs):
            stream = original(path, *args, **kwargs)
            if path == self.f.path:
                opened.append(stream)
            return stream
        with patch.object(Path, 'open', track):
            owned = self.f.controller.open_recording(RUN)
        try:
            self.assertEqual(len(opened), 1)
            self.assertIs(owned.stream, opened[0])
            self.assertEqual(owned.stream.tell(), 0)
            self.assertEqual((owned.size, owned.sha256), (len(DATA), SHA))
            # Root playback remains separate; this verifies exact retained bytes.
            with patch.object(Path, 'open', side_effect=AssertionError('No reopen after admission')):
                self.assertEqual(owned.stream.read(), DATA)
        finally:
            owned.stream.close()

    def test_only_terminal_drained_journal_zero_run_can_admit_recording(self):
        original = deepcopy(self.f.status)
        for change in ({'state':'running'}, {'state':'failed'}, {'drain_state':'pending'},
                       {'journal_pending':1}, {'journal_pending':False}):
            with self.subTest(change=change):
                self.f.status = {**original, **change}; self.f.write_status()
                self.error('run_not_terminal_drained')
        self.f.status = {**original, 'state':'stopped'}; self.f.write_status()
        owned = self.f.controller.open_recording(RUN)
        owned.stream.close()

    def test_manifest_scope_digest_and_fixed_retained_filename_are_required(self):
        original = deepcopy(self.f.retention)
        for change in ({'run_id':str(UUID(int=999))}, {'input_sha256':'0'*64},
                       {'bytes':len(DATA)+1}, {'retained_file':'../other.mp4'},
                       {'mode':'external_path'}, {'origin_kind':'file_mtime'}):
            with self.subTest(change=change):
                self.f.retention = {**original, **change}; self.f.write_retention()
                self.error('recording_integrity_conflict')
        self.f.retention = original; self.f.write_retention()
        self.f.status['camera_id'] = str(UUID(int=999)); self.f.write_status()
        self.error('run_manifest_conflict')

    def test_corrupt_bytes_close_acquired_handle_and_never_fall_back_to_source(self):
        self.f.path.write_bytes(b'X'*len(DATA))
        original = Path.open; opened = []
        def track(path, *args, **kwargs):
            stream = original(path, *args, **kwargs)
            if path == self.f.path: opened.append(stream)
            return stream
        with patch.object(Path, 'open', track):
            self.error('recording_integrity_conflict')
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)
        self.f.path.unlink()
        self.error('recording_unavailable', 404)

    def test_reparse_component_and_invalid_identity_are_rejected_without_repair(self):
        original = Path.lstat
        def reparse(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == self.f.path:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
            return info
        before = {p.name:p.read_bytes() for p in self.f.directory.iterdir()}
        with patch.object(Path, 'lstat', reparse): self.error('recording_integrity_conflict')
        with self.assertRaises(PrototypeRunError) as caught:
            self.f.controller.open_recording('../not-a-run')
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual({p.name:p.read_bytes() for p in self.f.directory.iterdir()}, before)


class TrackedBytes(io.BytesIO):
    def __init__(self, data):
        super().__init__(data); self.read_sizes=[]
    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class RecordingResponseTests(unittest.IsolatedAsyncioTestCase):
    async def response(self, *, method='GET', headers=(), data=DATA, declared_size=None, stream=None):
        stream = stream if stream is not None else TrackedBytes(data)
        request = Request({'type':'http', 'method':method, 'path':'/recording',
            'headers':[(k.lower().encode(),v.encode()) for k,v in headers]})
        owned = OwnedRecording(stream, len(data) if declared_size is None else declared_size, SHA, 1763366400.)
        response = RecordingResponse(owned, request)
        messages=[]
        async def receive(): await asyncio.Event().wait()
        async def send(message): messages.append(message)
        await response(request.scope, receive, send)
        self.assertTrue(stream.closed)
        start=next(m for m in messages if m['type']=='http.response.start')
        hdr={k.decode().lower():v.decode() for k,v in start['headers']}
        self.assertEqual(hdr['cache-control'], 'private, no-store')
        self.assertEqual(hdr['x-content-type-options'], 'nosniff')
        return start['status'], hdr, b''.join(m.get('body',b'') for m in messages), stream

    async def test_full_closed_open_suffix_ranges_and_head_have_exact_bytes_headers(self):
        for raw, expected, status, content_range in (
            (None,DATA,200,None), ('bytes=2-6',DATA[2:7],206,f'bytes 2-6/{len(DATA)}'),
            ('bytes=7-',DATA[7:],206,f'bytes 7-{len(DATA)-1}/{len(DATA)}'),
            ('bytes=-5',DATA[-5:],206,f'bytes {len(DATA)-5}-{len(DATA)-1}/{len(DATA)}')):
            for method in ('GET','HEAD'):
                with self.subTest(raw=raw,method=method):
                    code, headers, body, stream=await self.response(method=method, headers=[] if raw is None else [('Range',raw)])
                    self.assertEqual(code,status); self.assertEqual(body,expected if method=='GET' else b'')
                    self.assertEqual(int(headers['content-length']),len(expected))
                    self.assertEqual(headers.get('content-range'),content_range)
                    self.assertEqual(headers['etag'],f'"{SHA}"')
                    self.assertTrue(headers['content-type'].startswith('video/mp4'))
                    self.assertEqual(bool(stream.read_sizes),method=='GET')

    async def test_if_range_only_matching_validator_preserves_partial_response(self):
        for validator, partial in ((f'"{SHA}"',True),(formatdate(1763366400.,usegmt=True),True),
                ('"different"',False), ('Wed, 01 Jan 2020 00:00:00 GMT',False), ('invalid',False)):
            code, _, body, _=await self.response(headers=[('Range','bytes=0-2'),('If-Range',validator)])
            self.assertEqual((code,body),(206,DATA[:3]) if partial else (200,DATA))

    async def test_malformed_multiple_and_unsatisfiable_ranges_are_private_and_head_bodyless(self):
        for raw,status,code in (('bytes=1-0',400,'invalid_recording_range'),
                ('bytes=0-1,3-4',400,'invalid_recording_range'),('items=0-1',400,'invalid_recording_range'),
                ('bytes=-0',416,'recording_range_unsatisfiable'),('bytes=999-',416,'recording_range_unsatisfiable')):
            for method in ('GET','HEAD'):
                actual,headers,body,stream=await self.response(method=method,headers=[('Range',raw)])
                self.assertEqual(actual,status); self.assertEqual(stream.read_sizes,[])
                if method=='GET':self.assertEqual(json.loads(body)['detail']['code'],code)
                else:self.assertEqual(body,b'')
                if status==416:self.assertEqual(headers['content-range'],f'bytes */{len(DATA)}')
        actual,_,_,_=await self.response(headers=[('Range','bytes=0-1'),('Range','bytes=3-4')])
        self.assertEqual(actual,400)

    async def test_reads_are_bounded_and_disconnect_send_failure_and_short_read_close_handle(self):
        data=b'Z'*(2*65536+3)
        _,_,body,stream=await self.response(data=data)
        self.assertEqual(body,data);self.assertTrue(all(0<n<=65536 for n in stream.read_sizes))
        for mode in ('disconnect','send_error','short_read'):
            with self.subTest(mode=mode):
                stream=TrackedBytes(b'x')
                response=RecordingResponse(OwnedRecording(stream,4,SHA,1763366400.),
                    Request({'type':'http','method':'GET','path':'/recording','headers':[]}))
                async def receive():
                    if mode=='disconnect':return {'type':'http.disconnect'}
                    await asyncio.Event().wait()
                async def send(message):
                    if mode=='send_error':raise OSError('inert disconnected client')
                if mode=='disconnect':await response({},receive,send)
                else:
                    with self.assertRaises(BaseExceptionGroup) as caught:await response({},receive,send)
                    def leaves(error):
                        return sum((leaves(e) for e in error.exceptions),[]) if isinstance(error,BaseExceptionGroup) else [error]
                    self.assertTrue(any(isinstance(e,OSError) for e in leaves(caught.exception)))
                self.assertTrue(stream.closed)


class ReviewSummaryBoundaryTests(unittest.TestCase):
    def test_read_only_whole_cohort_head_grain_and_scoped_aggregate_queries(self):
        with tempfile.TemporaryDirectory(prefix='review-summary-inert-') as root:
            f=RetainedFixture(Path(root)); calls=[]
            class Session:
                no_autoflush=nullcontext()
                def __enter__(self):return self
                def __exit__(self,*args):calls.append('closed')
                def execute(self,statement):
                    calls.append(statement)
                    if len(calls)==1:return None
                    return SimpleNamespace(one=lambda:(3,2),all=lambda:[('LV',2),('UNKNOWN',2)] if len(calls)==3 else [('left',1),('through',1),('right',1)])
            f.controller._sessions=Session
            result=f.controller.get_review_summary(RUN)
            self.assertEqual(result,dict(schema_version=1,run_id=RUN,session_id=SESSION,
                run_manifest_sha256=f.status['run_manifest_sha256'],review_basis='current_operator_heads',
                total_tracks=3,reviewed_tracks=2,unreviewed_tracks=1,crossings=4,turns=3,left=1,through=1,right=1,
                crossing_classes=dict(LV=2,MV=0,HV=0,MC=0,UNKNOWN=2)))
            self.assertEqual(str(calls[0]),'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            self.assertEqual(len(calls),5);self.assertEqual(calls[-1],'closed')
            for statement in calls[1:4]:
                compiled=statement.compile(dialect=postgresql.dialect())
                self.assertIn(UUID(CAMERA),compiled.params.values());self.assertIn(UUID(SESSION),compiled.params.values())
                self.assertNotIn('FOR UPDATE',str(compiled));self.assertNotIn('FOR SHARE',str(compiled))


class StudioReadOnlyRouteTests(unittest.TestCase):
    def test_native_routes_enforce_read_auth_private_errors_uuid_and_no_write_boundary(self):
        calls=[]; denied=[False]; streams=[]
        class Controller:
            def open_recording(self,run):
                calls.append(('recording',run));stream=TrackedBytes(DATA);streams.append(stream)
                return OwnedRecording(stream,len(DATA),SHA,1763366400.)
            def get_review_summary(self,run):
                calls.append(('summary',run));raise SQLAlchemyError('PRIVATE SQL detail must not escape')
        def read():
            if denied[0]:raise HTTPException(403,'Denied')
        def control():raise AssertionError('Read-only routes cannot invoke write control')
        app=FastAPI();controller=Controller()
        app.include_router(create_prototype_run_router(controller=controller,require_read=read,require_control=control))
        with TestClient(app) as client:
            for method in ('GET','HEAD'):
                response=client.request(method,f'/api/prototype/runs/{RUN}/recording',headers={'Range':'bytes=1-3'})
                self.assertEqual(response.status_code,206)
                self.assertEqual(response.content,DATA[1:4] if method=='GET' else b'')
                self.assertTrue(streams[-1].closed)
            for path,status in ((f'{RUN}/review-summary',503),('bad/recording',422)):
                response=client.get('/api/prototype/runs/'+path)
                self.assertEqual(response.status_code,status)
                self.assertNotIn('PRIVATE',response.text)
                self.assertEqual(response.headers['cache-control'],'private, no-store')
                self.assertEqual(response.headers['x-content-type-options'],'nosniff')
            before=list(calls);denied[0]=True
            for suffix in ('recording','review-summary'):
                response=client.get(f'/api/prototype/runs/{RUN}/{suffix}')
                self.assertEqual(response.status_code,403)
                self.assertEqual(response.headers['cache-control'],'private, no-store')
                self.assertEqual(response.headers['x-content-type-options'],'nosniff')
            self.assertEqual(calls,before)
            denied[0]=False
            with patch('traffic_api.prototype_run_api.RecordingResponse',side_effect=ValueError('inert construction failure')):
                with self.assertRaisesRegex(ValueError,'inert construction failure'):
                    client.get(f'/api/prototype/runs/{RUN}/recording')
            self.assertTrue(streams[-1].closed)
