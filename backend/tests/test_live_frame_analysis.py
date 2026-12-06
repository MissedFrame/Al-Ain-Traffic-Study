"""B1 only: actual protocol/kernel, inert owned CPU child/pipes/clocks.

No HTTP, PG, TrackWriter, geometry persistence, physical camera or real model.
Worker replies below are explicitly synthetic protocol fixtures, not inference.
Real CPU/model/loader/persistence qualification belongs to Root's separate run.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from traffic_api import live_frame_protocol as protocol
from traffic_api.live_frame_kernel import LiveFrameKernel
from traffic_api.prototype_run_controller import WorkerCommand


def uid(value):return str(UUID(int=value))
MODEL_SHA='a'*64
PROTOCOL_SHA='b'*64
UTC=datetime(2026,11,17,8,tzinfo=timezone.utc)


def identity(**changes):
    value=dict(run_id=uid(1),segment_run_id=uid(2),camera_id=uid(3),session_id=uid(4),
        source_epoch=uid(5),segment_revision=0,capture_origin='automated_fixture',geometry_sha256=None)
    return {**value,**changes}


def jpeg(width=32,height=18):
    # Complete constant grayscale JPEG, one-symbol DC0/EOB tables. Two zero
    # bits per8x8 block; entropy is padded with1bits only to byte alignment.
    bits=2*((width+7)//8)*((height+7)//8)
    entropy=bytes(bits//8)+(bytes([(1<<(8-bits%8))-1]) if bits%8 else b'')
    return (bytes.fromhex('ffd8ffdb004300')+bytes([1])*64+bytes.fromhex('ffc0000b08')+
        height.to_bytes(2,'big')+width.to_bytes(2,'big')+bytes.fromhex('01011100ffc40026')+
        bytes([0,1]+[0]*15+[0,16,1]+[0]*15+[0])+bytes.fromhex('ffda0008010100003f00')+entropy+bytes.fromhex('ffd9'))


def request(owner=None,sequence=1,media_time=.25,**changes):
    owner=owner or identity();data=jpeg()
    value=dict(schema_version=1,run_id=owner['run_id'],segment_run_id=owner['segment_run_id'],
        session_id=owner['session_id'],source_epoch=owner['source_epoch'],segment_revision=owner['segment_revision'],
        sequence=sequence,browser_media_time=media_time,source_width=640,source_height=360,width=32,height=18,
        input_sha256=hashlib.sha256(data).hexdigest(),image_jpeg_base64=base64.b64encode(data).decode())
    return {**value,**changes}


def literal_hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()


class Clock:
    def __init__(self):self.seconds=100.;self.wall=UTC;self.reads=0;self.step=0.
    def monotonic(self):
        value=self.seconds;self.seconds+=self.step;return value
    def now(self):self.reads+=1;return self.wall
    def advance(self,seconds=1.):self.seconds+=seconds;self.wall+=timedelta(seconds=seconds)


class Replies:
    """Blocking binary pipe with deterministic admission barriers, no sleeps."""
    def __init__(self):self.queue=Queue();self.closed=False;self.limits=[];self.read_wait=Event()
    def put(self,value):
        self.queue.put(json.dumps(value,separators=(',',':')).encode()+b'\n' if isinstance(value,dict) else value)
    def readline(self,limit=-1):
        self.limits.append(limit)
        self.read_wait.set()
        row=self.queue.get()
        return row if limit<0 else row[:limit]
    def read(self,limit=-1):return self.readline(limit)
    def close(self):
        if not self.closed:self.closed=True;self.queue.put(b'')


class Commands:
    def __init__(self,callback):self.callback=callback;self.closed=False;self.pending=b''
    def write(self,value):
        if self.closed:raise OSError('Synthetic pipe closed')
        encoded=value.encode() if isinstance(value,str) else value
        self.pending+=encoded
        while b'\n' in self.pending:
            line,self.pending=self.pending.split(b'\n',1);self.callback(json.loads(line))
        return len(value)
    def flush(self):pass
    def close(self):self.closed=True


class Worker:
    def __init__(self,*,ready=True,block_frame=False):
        self.stdout=Replies();self.stderr=Replies();self.stdin=Commands(self.command)
        self.returncode=None;self.commands=[];self.ready_wait=Event();self.frame_wait=Event()
        self.block_frame=block_frame;self.held=None;self.response_change=None
        if ready:self.emit_ready()
    def poll(self):return self.returncode
    def emit_ready(self,**changes):
        self.stdout.put({**dict(v=1,type='ready',model_sha256=MODEL_SHA,protocol_sha256=PROTOCOL_SHA,
            runtime=dict(model='OTVision YoloFactory/YoloDetector',tracker='CPU motion tracker',runtime_backend='openvino',
                execution_provider='OpenVINOCPU',device='cpu',requested_device='cpu',fallback_reason=None,
                runtime_properties=dict(requested_threads=6,effective_threads=6,core_type='PCORE_ONLY',
                    num_streams=1,precision='FP32',inference_requests=1))),**changes})
        self.ready_wait.set()
    def command(self,value):
        self.commands.append(deepcopy(value))
        if value['type']=='reset':self.stdout.put(dict(v=1,type='reset_ack',identity=value['identity']))
        elif value['type']=='frame':
            if self.block_frame:self.held=value;self.frame_wait.set()
            else:self.emit_frame(value)
        elif value['type']=='stop':
            self.stdout.put(dict(v=1,type='stopped'));self.returncode=0;self.stdout.close();self.stderr.close()
        else:raise AssertionError('Unexpected synthetic command')
    def emit_frame(self,value=None):
        value=value or self.held;owner=value['identity'];r=value['request'];stamp=value['timestamp'];frame_id=value['frame_id']
        frame=dict(type='frame',session_id=owner['session_id'],frame_id=frame_id,timestamp=stamp,
            width=r['width'],height=r['height'],inference_ms=1.,inference_fps=1.,
            image_jpeg_base64=base64.b64encode(jpeg(16,9)).decode(),objects=[dict(track_id=f"{owner['session_id']}:1",
                label='car',confidence=.75,box=[0.,.25,.5,.75],confirmed=False,track_hits=1,
                first_frame_id=frame_id,first_seen_at=stamp,observed=True)],
            tracking=dict(algorithm='motion_v2',min_hits=3,max_lost_seconds=1.5,ended_ids=[]))
        result=dict(v=1,type='frame',identity=owner,sequence=r['sequence'],request_sha256=value['request_sha256'],
            input_sha256=r['input_sha256'],frame_id=frame_id,timestamp=stamp,clock_basis='server_receive_utc',
            browser_media_time=r['browser_media_time'],frame=frame)
        if self.response_change:self.response_change(result)
        self.stdout.put(result)


class Executor:
    def __init__(self,worker,clock):self.worker=worker;self.clock=clock;self.calls=[];self.spawned=Event()
    def spawn(self,command):self.calls.append(('spawn',command));self.spawned.set();return self.worker
    def request_stop(self,child):
        assert child is self.worker
        self.calls.append(('request_stop',child));child.returncode=0;child.stdout.close();child.stderr.close()
    def wait(self,child,timeout):
        assert child is self.worker
        self.calls.append(('wait',timeout));return child.returncode
    def kill(self,child):
        assert child is self.worker
        self.calls.append(('kill',child));child.returncode=-9;child.stdout.close();child.stderr.close()


def fixture(test,*,ready=True,block_frame=False):
    clock=Clock();worker=Worker(ready=ready,block_frame=block_frame);executor=Executor(worker,clock)
    command=WorkerCommand(('TEST_ONLY_OWNED_CHILD',),Path('.').resolve(),{'TEST_ONLY':'inert'},Path('inert-receipt'))
    kernel=LiveFrameKernel(command=command,executor=executor,model_sha256=MODEL_SHA,protocol_sha256=PROTOCOL_SHA,
        utc_now=clock.now,monotonic=clock.monotonic)
    test.addCleanup(lambda:kernel.close('test_cleanup'))
    return SimpleNamespace(kernel=kernel,worker=worker,executor=executor,clock=clock,command=command)


class LiveProtocolTests(unittest.TestCase):
    def assert_code(self,code,call):
        with self.assertRaises(protocol.LiveProtocolError) as caught:call()
        self.assertEqual(caught.exception.code,code)

    def test_declared_identity_exact_request_hash_and_real_jpeg_plane_are_independent(self):
        owner=identity();r=request();before=deepcopy(r)
        self.assertEqual(protocol.validate_identity(owner),owner)
        validated=protocol.validate_request(r)
        self.assertEqual(validated,r);self.assertEqual(r,before)
        self.assertEqual(protocol.sha256_json(validated),literal_hash(r))
        raw,width,height=protocol.decode_jpeg(r['image_jpeg_base64'],width=32,height=18)
        self.assertEqual((raw,width,height),(jpeg(),32,18))
        for changes in ({'geometry_sha256':'c'*64},{'segment_revision':True},{'capture_origin':'authenticated_usb'},
                {'session_id':'../path'},{'native_pts':9000}):
            self.assert_code('live_protocol_invalid',lambda:protocol.validate_identity({**owner,**changes}))
        configured=identity(segment_revision=1,geometry_sha256='c'*64)
        self.assertEqual(protocol.validate_identity(configured),configured)
        reset=identity(segment_run_id=uid(12),camera_id=uid(13),session_id=uid(14),segment_revision=1,geometry_sha256='c'*64)
        self.assertEqual(protocol.validate_reset(owner,reset),reset)
        for changes in ({'segment_run_id':owner['segment_run_id']},{'camera_id':owner['camera_id']},
                {'session_id':owner['session_id']},{'run_id':uid(99)},{'source_epoch':uid(99)}):
            self.assert_code('live_identity_conflict',lambda:protocol.validate_reset(owner,{**reset,**changes}))

    def test_request_hash_dimensions_aspect_bounds_and_client_detection_fields_fail_closed(self):
        cases=[({'input_sha256':'0'*64},'live_input_hash_conflict'),
            ({'width':31},'live_image_invalid'),({'source_width':360,'source_height':640},'live_image_invalid'),
            ({'sequence':True},'live_protocol_invalid'),({'sequence':0},'live_protocol_invalid'),
            ({'browser_media_time':float('nan')},'live_protocol_invalid'),
            ({'source_width':4097},'live_protocol_invalid'),({'objects':[]},'live_protocol_invalid'),
            ({'source_time':{'pts':1}},'live_protocol_invalid'),({'server_received_utc':'2026-11-17T08:00:00Z'},'live_protocol_invalid')]
        for changes,code in cases:
            with self.subTest(changes=changes):self.assert_code(code,lambda:protocol.validate_request(request(**changes)))
        oversized=b'\xff\xd8'+b'x'*(1024*1024)+b'\xff\xd9'
        for raw in (b'\xff\xd8truncated',oversized,jpeg()[:2]+b'\xff\xe1\x00\x08Exif\x00\x00'+jpeg()[2:]):
            self.assert_code('live_image_invalid',lambda:protocol.validate_request(request(
                input_sha256=hashlib.sha256(raw).hexdigest(),image_jpeg_base64=base64.b64encode(raw).decode())))

    def test_bounded_wire_rejects_partial_oversized_duplicate_nonfinite_and_nonobject_messages(self):
        self.assertEqual(protocol.read_bounded_line(io.BytesIO(b'')),None)
        self.assertEqual(protocol.read_bounded_line(io.BytesIO(b'{"v":1,"type":"stopped"}\n')),{'v':1,'type':'stopped'})
        self.assertEqual(protocol.MAX_LINE_BYTES,2*1024*1024)
        for raw in (b'{}',b'[]\n',b'{"v":1,"v":2}\n',b'{"n":NaN}\n',b'X'*(2*1024*1024+1)+b'\n',b'\xff\n'):
            with self.subTest(prefix=raw[:30]):
                with self.assertRaises(protocol.LiveProtocolError):protocol.read_bounded_line(io.BytesIO(raw))


class LiveFrameKernelTests(unittest.TestCase):
    def assert_code(self,code,call):
        with self.assertRaises(protocol.LiveProtocolError) as caught:call()
        self.assertEqual(caught.exception.code,code)

    def test_real_kernel_validates_exact_input_result_identity_clock_and_resized_processed_jpeg(self):
        f=fixture(self);owner=identity()
        self.assert_code('live_kernel_not_ready',lambda:f.kernel.process(request()))
        f.kernel.start(owner);r=request()
        value=f.kernel.process(r)
        self.assertEqual(value['identity'],owner)
        self.assertEqual((value['sequence'],value['frame_id'],value['reattached']),(1,1,False))
        self.assertEqual(value['request_sha256'],literal_hash(r));self.assertEqual(value['input_sha256'],r['input_sha256'])
        self.assertEqual(value['server_received_utc'],'2026-11-17T08:00:00.000000Z')
        self.assertEqual(value['clock_basis'],'server_receive_utc');self.assertEqual(value['browser_media_time'],.25)
        self.assertEqual((value['image_width'],value['image_height']),(16,9))
        self.assertEqual(value['image_sha256'],hashlib.sha256(jpeg(16,9)).hexdigest())
        self.assertNotEqual(value['image_sha256'],r['input_sha256'])
        frame=value['frame'];self.assertEqual((frame['width'],frame['height']),(32,18))
        self.assertEqual(frame['timestamp'],value['server_received_utc'])
        self.assertEqual(frame['objects'][0]['box'],[0.,.25,.5,.75])
        self.assertEqual(frame['objects'][0]['track_id'],f"{owner['session_id']}:1")
        self.assertNotIn('source_time',frame);self.assertNotIn('observation_anchor',json.dumps(value))
        self.assertEqual(len([c for c in f.worker.commands if c['type']=='frame']),1)

    def test_latest_exact_retry_is_cached_without_inference_or_clock_and_changed_old_gap_requests_conflict(self):
        f=fixture(self);f.kernel.start(identity());r=request();first=f.kernel.process(r);reads=f.clock.reads
        first['frame']['objects'][0]['box'][0]=.9
        retry=f.kernel.process(deepcopy(r))
        self.assertTrue(retry['reattached']);self.assertEqual(retry['frame']['objects'][0]['box'],[0.,.25,.5,.75])
        self.assertEqual(f.clock.reads,reads)
        self.assertEqual(len([c for c in f.worker.commands if c['type']=='frame']),1)
        self.assert_code('live_request_conflict',lambda:f.kernel.process(request(media_time=.26)))
        self.assert_code('live_sequence_conflict',lambda:f.kernel.process(request(sequence=3,media_time=.75)))
        f.clock.advance();second=f.kernel.process(request(sequence=2,media_time=.5))
        self.assertEqual(second['frame_id'],2)
        self.assert_code('live_sequence_conflict',lambda:f.kernel.process(r))

    def test_invalid_body_does_not_read_server_clock_or_consume_sequence_and_busy_does_not_queue(self):
        f=fixture(self,block_frame=True);f.kernel.start(identity());before=f.clock.reads
        self.assert_code('live_input_hash_conflict',lambda:f.kernel.process(request(input_sha256='0'*64)))
        self.assertEqual(f.clock.reads,before)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending=pool.submit(f.kernel.process,request())
            try:
                self.assertTrue(f.worker.frame_wait.wait(2),'Owned inference barrier not reached')
                self.assert_code('live_kernel_busy',lambda:f.kernel.process(request(sequence=2,media_time=.5)))
                self.assert_code('live_kernel_busy',lambda:f.kernel.reset(identity(segment_run_id=uid(12),
                    camera_id=uid(13),session_id=uid(14),segment_revision=1,geometry_sha256='c'*64)))
                self.assertEqual(len([c for c in f.worker.commands if c['type']=='frame']),1)
            finally:
                f.worker.block_frame=False
                if f.worker.held is not None:f.worker.emit_frame()
                else:f.kernel.close('test_barrier_failure')
            self.assertEqual(pending.result(timeout=2)['sequence'],1)
        f.clock.advance();self.assertEqual(f.kernel.process(request(sequence=2,media_time=.5))['frame_id'],2)

    def test_same_epoch_reset_preserves_owner_highwaters_but_assigns_fresh_segment_frame_and_track_ids(self):
        f=fixture(self);old=identity();f.kernel.start(old);f.kernel.process(request())
        new=identity(segment_run_id=uid(12),camera_id=uid(13),session_id=uid(14),segment_revision=1,geometry_sha256='c'*64)
        f.kernel.reset(new)
        reset=next(c for c in reversed(f.worker.commands) if c['type']=='reset')
        self.assertEqual(reset['identity'],new)
        self.assert_code('live_sequence_conflict',lambda:f.kernel.process(request(new,sequence=1,media_time=.5)))
        f.clock.advance();value=f.kernel.process(request(new,sequence=2,media_time=.5))
        self.assertEqual((value['sequence'],value['frame_id']),(2,1))
        self.assertEqual(value['identity'],new)
        self.assertEqual(value['frame']['objects'][0]['track_id'],f"{new['session_id']}:1")
        self.assertNotEqual(value['frame']['session_id'],old['session_id'])
        stale=fixture(self);stale.kernel.start(old);stale.kernel.process(request());stale.kernel.reset(new)
        stale.clock.advance()
        self.assert_code('live_source_conflict',lambda:stale.kernel.process(request(new,sequence=2,media_time=.25)))

    def test_source_epoch_aspect_change_and_clock_collision_cannot_reuse_admitted_owner(self):
        for kind in ('epoch','aspect','clock'):
            with self.subTest(kind=kind):
                f=fixture(self);old=identity();f.kernel.start(old);f.kernel.process(request())
                if kind=='epoch':
                    changed=identity(segment_run_id=uid(12),camera_id=uid(13),session_id=uid(14),source_epoch=uid(15),
                        segment_revision=1,geometry_sha256='c'*64)
                    with self.assertRaises(protocol.LiveProtocolError) as rejected:f.kernel.reset(changed)
                    self.assertIn(rejected.exception.code,('live_identity_conflict','live_source_conflict'))
                    f.clock.advance()
                    self.assert_code('live_source_conflict',lambda:f.kernel.process(request(sequence=2,media_time=.5)))
                elif kind=='aspect':
                    raw=jpeg(18,32)
                    self.assert_code('live_source_conflict',lambda:f.kernel.process(request(sequence=2,media_time=.5,
                        source_width=360,source_height=640,width=18,height=32,input_sha256=hashlib.sha256(raw).hexdigest(),
                        image_jpeg_base64=base64.b64encode(raw).decode())))
                else:
                    self.assert_code('live_clock_nonmonotonic',lambda:f.kernel.process(request(sequence=2,media_time=.5)))
                    f.clock.advance()
                    self.assert_code('live_clock_nonmonotonic',lambda:f.kernel.process(request(sequence=2,media_time=.5)))
                self.assertEqual(len([c for c in f.worker.commands if c['type']=='frame']),1)

    def test_malformed_or_mismatched_worker_response_is_not_empty_success_or_consumed_retry(self):
        mutations=[lambda r:r.update(identity={**r['identity'],'session_id':uid(99)}),
            lambda r:r.update(request_sha256='0'*64),lambda r:r.update(input_sha256='0'*64),
            lambda r:r.update(timestamp='2026-11-17T09:00:00Z'),lambda r:r.update(frame_id=2),
            lambda r:r['frame'].update(session_id=uid(99)),
            lambda r:r['frame'].update(source_time={'pts':1}),
            lambda r:r['frame']['objects'][0].update(track_id=f'{uid(99)}:1')]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                f=fixture(self);f.kernel.start(identity());f.worker.response_change=mutate
                self.assert_code('live_worker_protocol',lambda:f.kernel.process(request()))
                self.assert_code('live_worker_protocol',lambda:f.kernel.process(request()))
                self.assertEqual(len([c for c in f.worker.commands if c['type']=='frame']),1)

    def test_stop_during_startup_and_inflight_is_independent_of_operation_lock_and_reaps_only_owned_child(self):
        for startup in (True,False):
            with self.subTest(startup=startup):
                f=fixture(self,ready=not startup,block_frame=not startup)
                if not startup:f.kernel.start(identity())
                with ThreadPoolExecutor(max_workers=2) as pool:
                    pending=pool.submit(f.kernel.start,identity()) if startup else pool.submit(f.kernel.process,request())
                    barrier=f.worker.stdout.read_wait if startup else f.worker.frame_wait
                    try:
                        self.assertTrue(barrier.wait(2),'Owned operation not waiting')
                        # Independent future makes an operation-lock deadlock
                        # fail at an owned watchdog; finally releases fake I/O.
                        closing=pool.submit(f.kernel.close,'explicit_test_stop')
                        close=closing.result(timeout=2)
                        self.assertTrue(close['completed']);self.assertEqual(close['returncode'],0)
                        with self.assertRaises(protocol.LiveProtocolError):pending.result(timeout=2)
                        self.assertEqual(f.kernel.close('idempotent_repeat'),close)
                        self.assert_code('live_kernel_closed',lambda:f.kernel.process(request()))
                    finally:f.worker.stdout.close();f.worker.stderr.close()
                waits=[c[1] for c in f.executor.calls if c[0]=='wait']
                self.assertTrue(all(0<=timeout<=5 for timeout in waits));self.assertLessEqual(sum(waits),5)
                self.assertTrue(f.worker.stdin.closed)
                self.assertEqual(len([c for c in f.executor.calls if c[0]=='spawn']),1)

    def test_close_accepts_windows_flush_error_when_pipe_confirms_closed(self):
        f = fixture(self)
        f.kernel.start(identity())
        stdin = f.worker.stdin
        close_stdin = stdin.close

        def close_and_raise():
            close_stdin()
            raise OSError(22, 'Synthetic flush error after stream closure')

        with patch.object(stdin, 'close', side_effect=close_and_raise) as close:
            receipt = f.kernel.close('test_stop')
            self.assertTrue(stdin.closed)
            self.assertEqual(receipt, {'completed': True, 'returncode': 0, 'error_code': None})
            self.assertEqual(f.kernel.close('retry'), receipt)
            close.assert_called_once()

    def test_close_remains_incomplete_and_retries_if_pipe_closure_is_unverified(self):
        for first_error in (None, OSError('Synthetic error with pipe still open')):
            with self.subTest(first_error=first_error):
                f = fixture(self)
                f.kernel.start(identity())
                stdin = f.worker.stdin
                close_stdin = stdin.close

                def first_close():
                    if first_error is not None:
                        raise first_error
                    stdin.closed = None

                with patch.object(stdin, 'close', side_effect=first_close) as close:
                    receipt = f.kernel.close('test_stop')
                    self.assertFalse(receipt['completed'])
                    self.assertEqual(receipt['error_code'], 'live_cleanup_incomplete')
                    close.assert_called_once()
                with patch.object(stdin, 'close', side_effect=close_stdin) as retry:
                    self.assertTrue(f.kernel.close('retry')['completed'])
                    self.assertTrue(stdin.closed)
                    retry.assert_called_once()

    def test_close_requires_executor_wait_in_addition_to_child_poll(self):
        f = fixture(self)
        f.kernel.start(identity())
        with patch.object(f.executor, 'wait', return_value=None):
            receipt = f.kernel.close('test_stop')
            self.assertEqual(f.worker.poll(), 0)
            self.assertFalse(f.worker.stdin.closed)
            self.assertFalse(receipt['completed'])
            self.assertIsNone(receipt['returncode'])
        self.assertTrue(f.kernel.close('retry')['completed'])
        self.assertTrue(f.worker.stdin.closed)

    def test_close_during_identity_validation_prevents_late_child_launch(self):
        f = fixture(self)
        validating = Event()
        allow_validation = Event()

        def blocked_validation(value):
            validating.set()
            if not allow_validation.wait(2):
                raise TimeoutError('Test did not release identity validation')
            return protocol.validate_identity(value)

        with patch('traffic_api.live_frame_kernel.validate_identity', side_effect=blocked_validation):
            with ThreadPoolExecutor(max_workers=1) as pool:
                starting = pool.submit(f.kernel.start, identity())
                try:
                    self.assertTrue(validating.wait(2))
                    self.assertTrue(f.kernel.close('test_stop')['completed'])
                finally:
                    allow_validation.set()
                self.assert_code('live_kernel_closed', lambda: starting.result(timeout=2))
        self.assertFalse(f.executor.spawned.is_set())

    def test_wrong_readiness_eof_partial_line_and_exchange_timeout_fail_without_a_frame(self):
        for kind in ('model','protocol','eof','partial','timeout'):
            with self.subTest(kind=kind):
                f=fixture(self,ready=False)
                if kind=='model':f.worker.emit_ready(model_sha256='0'*64)
                elif kind=='protocol':f.worker.emit_ready(protocol_sha256='0'*64)
                elif kind=='eof':f.worker.returncode=1;f.worker.stdout.close()
                elif kind=='partial':f.worker.stdout.put(b'{"v":1,"type":"ready"}')
                elif kind=='timeout':f.clock.step=31.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending=pool.submit(f.kernel.start,identity())
                    try:
                        self.assertTrue(f.worker.stdout.read_wait.wait(2))
                        with self.assertRaises(protocol.LiveProtocolError):pending.result(timeout=2)
                    finally:f.kernel.close('test_cleanup');f.worker.stdout.close();f.worker.stderr.close()
                self.assertEqual(len([c for c in f.worker.commands if c['type']=='frame']),0)


class SharedAnalysisSlotTests(unittest.TestCase):
    """B2 pure arbitration is exercised, never replaced by a lock mock."""
    def test_concurrent_file_live_admission_has_one_owner_and_same_unfenced_retry_is_idempotent(self):
        from threading import Barrier
        slot=protocol.AnalysisSlot();barrier=Barrier(3)
        def acquire(kind,owner):
            barrier.wait(timeout=2)
            try:slot.acquire(kind,owner);return kind,owner,'accepted'
            except protocol.AnalysisBusy as error:return kind,owner,error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(acquire,'file',uid(101));b=pool.submit(acquire,'live',uid(102));barrier.wait(timeout=2)
            results=[a.result(timeout=2),b.result(timeout=2)]
        self.assertEqual(sorted(row[2] for row in results),['accepted','analysis_busy'])
        kind,owner,_=next(row for row in results if row[2]=='accepted')
        self.assertEqual(slot.snapshot(),((kind,owner,False),))
        slot.acquire(kind,owner);self.assertEqual(slot.snapshot(),((kind,owner,False),))
        slot.release(kind,owner,drained=True,child_exited=True);self.assertEqual(slot.snapshot(),())

    def test_release_requires_exact_owner_and_positive_closed_and_drained_proofs(self):
        slot=protocol.AnalysisSlot();slot.acquire('live',uid(101))
        for kind,owner,drained,exited in (('file',uid(101),True,True),('live',uid(102),True,True),
                ('live',uid(101),False,True),('live',uid(101),True,False),('live',uid(101),1,True)):
            with self.subTest(kind=kind,owner=owner,drained=drained,exited=exited):
                with self.assertRaises(protocol.AnalysisBusy):slot.release(kind,owner,drained=drained,child_exited=exited)
                self.assertEqual(slot.snapshot(),(('live',uid(101),False),))
        slot.release('live',uid(101),drained=True,child_exited=True)
        slot.release('live',uid(101),drained=True,child_exited=True)
        self.assertEqual(slot.snapshot(),())

    def test_restored_same_key_and_multiple_unresolved_owners_remain_fenced_until_each_recovered(self):
        slot=protocol.AnalysisSlot();slot.restore('live',uid(101));slot.restore('file',uid(102))
        original=slot.snapshot();self.assertIsInstance(original,tuple)
        self.assertEqual(set(original),{('live',uid(101),True),('file',uid(102),True)})
        for kind,owner in (('live',uid(101)),('file',uid(102)),('live',uid(103))):
            with self.assertRaises(protocol.AnalysisBusy):slot.acquire(kind,owner)
        slot.release('live',uid(101),drained=True,child_exited=True)
        with self.assertRaises(protocol.AnalysisBusy):slot.acquire('file',uid(102))
        slot.release('file',uid(102),drained=True,child_exited=True)
        slot.acquire('live',uid(103));self.assertEqual(slot.snapshot(),(('live',uid(103),False),))
        self.assertEqual(set(original),{('live',uid(101),True),('file',uid(102),True)})


class ClosedLiveReportContractTests(unittest.TestCase):
    """Actual pure retained exporter, synthetic rows; no async HTTP/PG claim."""
    def helpers(self):
        import importlib.util
        path=Path(__file__).resolve().parents[2]/'study_tools/tests/test_prototype_workflow_reports.py'
        spec=importlib.util.spec_from_file_location('live_report_fixture_helpers',path)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        return module

    def live(self,helpers):
        study,recorded,rows=helpers.prototype_fixture()
        study['study_id']=uid(31001);study['name']='Synthetic stopped-live report ONLY'
        run=dict(version=2,source_kind='browser_live',capture_origin='automated_fixture',run_id=uid(31002),
            run_manifest_sha256='6'*64,final_status_sha256='7'*64,camera_id=recorded['camera_id'],session_id=recorded['session_id'],
            model_id=recorded['model_id'],model_sha256=recorded['model_sha256'],config_sha256=recorded['config_sha256'],
            geometry_revision=1,geometry_sha256='8'*64,geometry_effective_frame_id=1,source_epoch=uid(31003),
            clock_basis='server_receive_utc',source_manifest_sha256='9'*64,observed_start=recorded['observed_start'],
            observed_end=recorded['observed_end'],processed_frames=12,accepted_frames=12,rejected_frames=0,
            persisted_passages=12,persisted_turns=3,state='stopped',drain_state='drained',retention=None,
            test_only=True,field_accepted=False)
        study['prototype_profile'].update(run_id=run['run_id'],run_manifest_sha256=run['run_manifest_sha256'])
        return study,run,rows

    def snapshot(self,root,study,run,rows,helpers,*,source_change=None):
        from study_tools.contracts import digest
        from study_tools.spool import BASE_RAW_COLUMNS,SpoolWriter
        from study_tools.prototype_reports import (OPERATOR_REVIEW_COLUMNS,REVIEW_SELECTION_COLUMNS,
            PROTOTYPE_SNAPSHOT_TABLES,live_source_provenance)
        writer=SpoolWriter(root,study,schema_version=5)
        raw={**BASE_RAW_COLUMNS,'operator_reviews':OPERATOR_REVIEW_COLUMNS,'review_selections':REVIEW_SELECTION_COLUMNS}
        try:
            for name in PROTOTYPE_SNAPSHOT_TABLES:
                columns=raw.get(name,['id']);order=['track_id'] if name in ('operator_reviews','review_selections') else ['id']
                writer.write(name,columns,sorted(rows.get(name,[]),key=lambda r:tuple(r[k] for k in order)),order)
            live_source=live_source_provenance(run)
            if source_change:live_source.update(source_change)
            return writer.publish(dict(state='read_only_snapshot',authoritative=True,transaction='repeatable_read_read_only',
                selection=deepcopy(study['source_selection']),run=deepcopy(run),live_source=live_source,
                profile_sha256=digest(study['prototype_profile']),narrative_sha256=digest(study['narrative']),
                review_selection_sha256=helpers.literal_cut(rows['review_selections']),synthetic=True,
                scope='TEST_ONLY unit exporter rows; not PG/CPU/camera/field evidence'),[])
        finally:writer.abort()

    def test_recorded_v1_and_closed_live_v2_packages_reopen_literal_unknown_passage_turns_and_preserve_old_bytes(self):
        import tempfile
        from study_tools.acceptance import evaluate_study
        from study_tools.reporting import build_package
        from study_tools.prototype_reports import live_source_provenance
        from unittest.mock import patch
        from reportlab.platypus import Paragraph
        helpers=self.helpers()
        with tempfile.TemporaryDirectory(prefix='closed-live-report-contract-') as temporary:
            root=Path(temporary);old_study,old_run,old_rows=helpers.prototype_fixture()
            old_snapshot=helpers.write_snapshot(root,old_study,old_run,old_rows)
            old_eval=evaluate_study(old_study,root,derived={'snapshot':old_snapshot})
            old_dir=root/'recorded-package';old_manifest=build_package(old_study,old_eval,old_dir,project_root=root,sheet_row_limit=2)
            old_snapshot_dir=(root/old_snapshot['manifest_ref']).parent
            old_files={p.relative_to(root).as_posix():p.read_bytes() for base in (old_dir,old_snapshot_dir)
                for p in base.rglob('*') if p.is_file()}
            study,run,rows=self.live(helpers);snapshot=self.snapshot(root,study,run,rows,helpers)
            evaluation=evaluate_study(study,root,derived={'snapshot':snapshot})
            self.assertEqual(evaluation['summary'],dict(passages=12,turning_occurrences=3,
                class_counts=dict(LV=5,MV=2,HV=1,MC=1,UNKNOWN=3)))
            self.assertEqual(sum(r['status']=='unreviewed' for r in rows['review_selections']),2)
            self.assertEqual(sum(r['status']=='unresolved' for r in rows['review_selections']),1)
            source=live_source_provenance(run)
            self.assertEqual(source['clock_basis'],'server_receive_utc');self.assertEqual(source['capture_origin'],'automated_fixture')
            self.assertEqual(source['time_scope'],'partial_server_receive_operational_evidence')
            for flag in ('physical_capture_utc_verified','native_pts_available','retained_recording_available'):
                self.assertIs(source[flag],False)
            self.assertEqual(evaluation['live_source'],source)
            texts=[]
            def paragraph(text,*args,**kwargs):texts.append(str(text));return Paragraph(text,*args,**kwargs)
            package=root/'live-package'
            with patch('reportlab.platypus.Paragraph',side_effect=paragraph):
                manifest=build_package(study,evaluation,package,project_root=root,sheet_row_limit=2)
            helpers.PrototypeWorkflowReportTests.verify_package(self,package,manifest)
            self.assertEqual(manifest['run'],run);self.assertEqual(manifest['live_source'],source)
            self.assertNotIn('live_source',old_manifest)
            self.assertEqual({r['study_class']:int(r['observed_passages']) for r in helpers.read_csv(package,manifest,'class_summary')},
                {'LV':5,'MV':2,'HV':1,'MC':1,'UNKNOWN':3})
            self.assertEqual({r['route']:int(r['observed_turning_events']) for r in helpers.read_csv(package,manifest,'turning_summary')},
                {'north:left:east':1,'north:through:south':1,'north:right:west':1})
            for row in helpers.read_csv(package,manifest,'class_summary'):
                self.assertEqual(row['live_clock_basis'],'server_receive_utc');self.assertEqual(row['live_capture_origin'],'automated_fixture')
                self.assertEqual(row['live_source_epoch'],run['source_epoch']);self.assertEqual(row['live_geometry_sha256'],run['geometry_sha256'])
            self.assertNotIn('live_clock_basis',helpers.read_csv(old_dir,old_manifest,'class_summary')[0])
            self.assertFalse({'speed_raw','speed_summary','speed_measurements','heading_summary','travel_direction'} & {t['name'] for t in manifest['tables']})
            rendered=' '.join(texts).lower()
            self.assertIn('server-receive',rendered);self.assertIn('automated_fixture',rendered)
            self.assertIn('not physical capture utc',rendered)
            self.assertTrue((package/'report.pdf').read_bytes().startswith(b'%PDF-'))
            for name,content in old_files.items():self.assertEqual((root/name).read_bytes(),content)

    def test_unconfigured_active_undrained_native_coercion_and_changed_frozen_live_provenance_are_rejected(self):
        import tempfile
        from study_tools.prototype_reports import validate_run_binding,PrototypeTables
        from study_tools.spool import SnapshotIntegrityError
        helpers=self.helpers();study,run,rows=self.live(helpers)
        self.assertEqual(validate_run_binding(run,study['prototype_profile'],study['source_selection']),run)
        for changes in ({'geometry_revision':0},{'accepted_frames':0},{'state':'tracking'},
                {'drain_state':'pending'},{'clock_basis':'native_pts'},{'input_id':'pretend-recording'},
                {'retention':{'mode':'retained_input_copy'}},{'field_accepted':True}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):validate_run_binding({**run,**changes},study['prototype_profile'],study['source_selection'])
        with tempfile.TemporaryDirectory(prefix='live-frozen-source-contract-') as temporary:
            root=Path(temporary)
            with self.assertRaises((ValueError,SnapshotIntegrityError)):
                snapshot=self.snapshot(root,study,run,rows,helpers,source_change={'clock_basis':'native_pts'})
                with PrototypeTables(root,study,snapshot):pass


def geometry_request(view,operation=None):
    from traffic_api.passage_engine import validate_config as count_config
    from traffic_api.turning_engine import validate_config as turn_config
    from test_prototype_workflow_api import _contexts
    count,turn=_contexts()
    return dict(schema_version=1,operation_id=operation or uid(4010),expected_segment_revision=view['segment']['geometry_revision'],
        source_epoch=view['source_epoch'],source_width=640,source_height=360,
        counting_config=count_config(count['lines'][0]['config']),turning_config=turn_config(turn['config']))


def frame_request(view,sequence,media_time):
    return request(dict(run_id=view['run_id'],segment_run_id=view['segment']['segment_run_id'],
        session_id=view['segment']['session_id'],source_epoch=view['source_epoch'],
        segment_revision=view['segment']['geometry_revision']),sequence=sequence,media_time=media_time)


def start_request(**changes):
    return {**dict(schema_version=1,operation_id=uid(4001),source_epoch=uid(4002),source_width=640,source_height=360,
        capture_origin='automated_fixture',source_label='Synthetic browser-frame protocol ONLY'),**changes}


from contextlib import contextmanager
@contextmanager
def live_controller_fixture(*,allow_unprepared_failure=False,real_journal=False):
    """Real B2 controller AND B1 kernel; fake only model child/PG/writer.

    Metadata objects use actual ORM constructors but stay entirely in memory.
    This cannot prove PG transactions, real counts or native inference. Optional
    real_journal exercises a new TEMP SQLite DB/guard, never TrackWriter SQL.
    """
    import tempfile
    import sqlite3
    from urllib.parse import urlsplit,unquote
    from contextlib import nullcontext
    from unittest.mock import patch
    from uuid import uuid4
    from traffic_api.models import AnalysisSession,Camera,CountingLine,ModelVersion,TurningConfiguration,VehicleTrack
    from traffic_api.live_run_controller import LiveRunController
    with tempfile.TemporaryDirectory(prefix='live-orchestration-inert-') as temporary:
        root=Path(temporary).resolve()
        if real_journal:root=root/'owned journal space';root.mkdir()
        clock=Clock();slot=protocol.AnalysisSlot()
        state=SimpleNamespace(rows={},tracks={},workers=[],executors=[],kernels=[],writers=[],enqueue=[],
            accept=True,pending=0,bad_watermark=False,block_start=False,block_geometry=False,
            reset_entered=Event(),drain_entered=Event(),release_drain=Event(),block_drain=False,commits=0,journals=[])
        state.rows[(ModelVersion,UUID(uid(4003)))]=SimpleNamespace(id=UUID(uid(4003)),weights_sha256=MODEL_SHA)
        sentinel=Camera(id=UUID(uid(4099)),site_id=UUID(uid(4004)),name='Unrelated existing active camera',
            media_path='existing-only',is_enabled=True,is_active=True)
        state.rows[(Camera,sentinel.id)]=sentinel
        class Session:
            no_autoflush=nullcontext()
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def get(self,entity,key):return state.tracks.get(key) if entity is VehicleTrack else state.rows.get((entity,key))
            def add(self,row):state.rows[(type(row),row.id)]=row
            def commit(self):state.commits+=1
            def rollback(self):pass
            def scalar(self,statement):return 0
            def scalars(self,statement):return SimpleNamespace(all=lambda:[],first=lambda:None)
        class Writer:
            def __init__(self,*args,**kwargs):
                self.camera=None;self.configs=None;state.writers.append(self)
                if real_journal:
                    # New TEMP DB only. The real-reader regression deliberately
                    # exercises SQLite/its existing guard, not TrackWriter SQL.
                    connection=sqlite3.connect(str(args[1]))
                    try:
                        connection.execute('CREATE TABLE track_outbox (id INTEGER PRIMARY KEY)');connection.commit()
                    finally:connection.close()
                else:
                    with Path(args[1]).open('xb') as journal:journal.write(b'TEST_ONLY journal I/O boundary')
            def prepare_capture(self,camera,model,**configs):self.camera=camera;self.model=model;self.configs=deepcopy(configs)
            def open(self):pass
            def submit_frame(self,camera,sid,number,stamp,objects,*args,**kwargs):
                state.enqueue.append(dict(camera=str(camera),session=str(sid),number=number,configs=deepcopy(self.configs),kwargs=kwargs))
                if not state.accept:return False
                key=(AnalysisSession,UUID(str(sid)));row=state.rows.get(key)
                if row is None:
                    row=SimpleNamespace(id=key[1],camera_id=camera,model_version_id=self.model,
                        started_at=protocol.parse_utc(stamp),ended_at=None,last_frame_id=number)
                    state.rows[key]=row
                row.last_frame_id=number
                for obj in objects:
                    source_id=int(obj['track_id'].rsplit(':',1)[1])
                    if not any(t.session_id==row.id and t.source_track_id==source_id for t in state.tracks.values()):
                        track_id=uuid4();state.tracks[track_id]=SimpleNamespace(id=track_id,camera_id=camera,
                            session_id=row.id,source_track_id=source_id,detector_model_id=self.model,label=obj['label'])
                return True
            def snapshot(self):return {'pending':state.pending,'journal_pending':state.pending}
            def end_session(self,sid,reason):
                if state.block_drain:
                    state.drain_entered.set()
                    if not state.release_drain.wait(2):return False
                row=state.rows.get((AnalysisSession,UUID(str(sid))))
                if row is not None:
                    row.ended_at=clock.wall
                    if state.bad_watermark:row.last_frame_id=0
                return True
            def close(self,**kwargs):return {'completed':True,'ingress_pending':0,'journal_pending':0}
        class LiveWorker(Worker):
            def __init__(self):
                super().__init__(ready=not state.block_start);self.reset_count=0;self.first={}
                self.response_change=self.annotate
            def command(self,value):
                if value['type']=='reset':
                    self.reset_count+=1
                    if state.block_geometry and self.reset_count>1:
                        self.commands.append(deepcopy(value));state.reset_entered.set();return
                return super().command(value)
            def annotate(self,result):
                row=result['frame'];sid=row['session_id'];number=row['frame_id']
                self.first.setdefault(sid,row['timestamp'])
                obj=row['objects'][0];obj.update(track_hits=number,first_frame_id=1,
                    first_seen_at=self.first[sid],confirmed=number>=3)
        def kernel_factory(owner):
            class LiveExecutor(Executor):
                def __init__(self,worker,clock):super().__init__(worker,clock);self.stopped=Event()
                def request_stop(self,child):
                    super().request_stop(child);self.stopped.set()
            worker=LiveWorker();executor=LiveExecutor(worker,clock)
            command=WorkerCommand(('TEST_ONLY_OWNED_LIVE_CHILD',),root,{'TEST_ONLY':'inert'},root/'inert-receipt')
            kernel=LiveFrameKernel(command=command,executor=executor,model_sha256=MODEL_SHA,protocol_sha256=PROTOCOL_SHA,
                utc_now=clock.now,monotonic=clock.monotonic)
            state.workers.append(worker);state.executors.append(executor);state.kernels.append(kernel)
            return kernel
        kwargs=dict(session_factory=Session,site_id=uid(4004),model_id=uid(4003),model_sha256=MODEL_SHA,
            kernel_factory=kernel_factory,analysis_slot=slot,private_root=root,monotonic=clock.monotonic)
        def read_journal(location,**options):
            parsed=urlsplit(location);path=Path(unquote(parsed.path)).resolve()
            if not (parsed.scheme=='file' and not parsed.netloc and parsed.query=='mode=ro' and
                    path.is_relative_to(root) and path.name=='journal.sqlite' and options.get('uri') is True):
                raise AssertionError('Unexpected writable/foreign journal open')
            marker={'location':location,'closed':False};state.journals.append(marker)
            class Journal:
                def execute(self,statement):
                    if statement!='SELECT COUNT(*) FROM track_outbox':raise AssertionError('Unexpected journal query')
                    return SimpleNamespace(fetchone=lambda:(state.pending,))
                def close(self):marker['closed']=True
            return Journal()
        with patch('traffic_api.live_run_controller.TrackWriter',Writer), \
                (nullcontext() if real_journal else patch('traffic_api.live_run_controller.sqlite3.connect',side_effect=read_journal)):
            controller=LiveRunController(**kwargs);controllers=[controller]
            def admitted(payload=None):
                view=controller.start(payload or start_request())
                if not controller._owners[view['run_id']].startup_done.wait(2):raise AssertionError('Synthetic startup did not finish')
                view=controller.get(view['run_id'])
                if view['state']!='tracking':raise AssertionError('Synthetic startup failed: '+str(view))
                return view
            def restart():
                other=LiveRunController(**{**kwargs,'analysis_slot':protocol.AnalysisSlot()});controllers.append(other);return other
            try:yield SimpleNamespace(controller=controller,state=state,clock=clock,slot=slot,root=root,start=admitted,
                restart=restart,sentinel=sentinel,Session=Session)
            finally:
                state.block_drain=False;state.release_drain.set();state.pending=0;state.bad_watermark=False
                for owned in reversed(controllers):
                    closed=owned.close(timeout=2)
                    if not closed['completed']:
                        # The bad-model negative may retain a fenced, unprepared
                        # operation. No child was ever admitted; do not fake a
                        # successful durable recovery or erase its owner files.
                        if not (allow_unprepared_failure and closed['child_exited'] and
                                all(not any(c[0]=='spawn' for c in e.calls) for e in state.executors)):
                            raise AssertionError('Owned synthetic live controller did not close: '+str(closed))


class LiveOrchestrationTests(unittest.TestCase):
    def assert_error(self,code,call,status=None):
        from traffic_api.live_run_controller import LiveRunError
        with self.assertRaises(LiveRunError) as caught:call()
        self.assertEqual(caught.exception.code,code)
        if status is not None:self.assertEqual(caught.exception.status_code,status)

    def test_start_and_frame_retries_preserve_owner_operation_and_one_processed_enqueue_receipt(self):
        with live_controller_fixture() as f:
            self.assert_error('invalid_live_request',lambda:f.controller.start(start_request(source='rtsp://not-allowed')),422)
            self.assertEqual(len(f.state.kernels),0)
            view=f.start();owner=view['run_id'];first_segment=deepcopy(view['segment'])
            self.assertEqual(f.controller.start(start_request())['run_id'],owner)
            self.assert_error('live_operation_conflict',lambda:f.controller.start(start_request(source_label='Changed')),409)
            self.assertEqual(len(f.state.kernels),1)
            for name in ('passages','turns','left','through','right'):self.assertIsNone(view['segment'][name])
            self.assertEqual(view['segment']['counts_state'],'setup_required')
            r=frame_request(view,1,.25);f.state.accept=False
            self.assert_error('live_persistence_unavailable',lambda:f.controller.submit_frame(owner,r),503)
            geometry=geometry_request(view);commits=f.state.commits
            self.assert_error('live_busy',lambda:f.controller.save_geometry(owner,geometry),429)
            self.assertEqual(f.state.commits,commits)
            self.assertEqual(f.controller.get(owner)['segment']['segment_run_id'],first_segment['segment_run_id'])
            self.assertEqual(f.state.workers[0].reset_count,1,'No reset or new segment before exact pending frame is accepted')
            self.assert_error('live_busy',lambda:f.controller.submit_frame(owner,frame_request(view,2,.5)),429)
            self.assertEqual(len([c for c in f.state.workers[0].commands if c['type']=='frame']),1)
            f.state.accept=True;ack=f.controller.submit_frame(owner,deepcopy(r))
            self.assertTrue(ack['ingress']['accepted']);self.assertNotIn('image_jpeg_base64',ack['request'])
            self.assertEqual(ack['request'],{k:v for k,v in r.items() if k!='image_jpeg_base64'})
            retry=f.controller.submit_frame(owner,deepcopy(r));self.assertTrue(retry['result']['reattached'])
            self.assertEqual(len(f.state.enqueue),2,'one refused enqueue plus one accepted; ACK retry cannot enqueue again')
            self.assertEqual(len([c for c in f.state.workers[0].commands if c['type']=='frame']),1)
            path=f.root/'live-runs'/owner/'segments'/first_segment['segment_run_id']/'accepted-frames.ndjson'
            self.assertEqual(len(path.read_bytes().splitlines()),1)
            activation=f.controller.save_geometry(owner,geometry)
            self.assertFalse(activation['reattached']);self.assertEqual(activation['effective_after_sequence'],1)
            current=f.controller.get(owner);f.clock.advance()
            later=f.controller.submit_frame(owner,frame_request(current,2,.5))
            self.assertEqual((later['result']['sequence'],later['result']['frame_id']),(2,1))
            new_path=f.root/'live-runs'/owner/'segments'/activation['segment_run_id']/'accepted-frames.ndjson'
            records=[json.loads(line) for line in new_path.read_bytes().splitlines()]
            self.assertEqual([(row['sequence'],row['frame_id']) for row in records],[(2,1)])
            self.assertEqual(len(path.read_bytes().splitlines()),1)
            self.assertTrue(f.sentinel.is_active);self.assertTrue(f.sentinel.is_enabled)

    def test_model_hash_mismatch_rejects_public_start_before_metadata_or_worker_admission(self):
        from traffic_api.models import ModelVersion
        with live_controller_fixture(allow_unprepared_failure=True) as f:
            model=f.state.rows[(ModelVersion,UUID(uid(4003)))];model.weights_sha256='0'*64
            view=f.controller.start(start_request());owner=view['run_id']
            self.assertTrue(f.controller._owners[owner].startup_done.wait(2))
            failed=f.controller.get(owner)
            self.assertIn(failed['state'],('stopping','failed'))
            self.assertEqual(failed['error_code'],'live_worker_unavailable')
            self.assertEqual(f.state.commits,0);self.assertEqual(f.state.enqueue,[])
            self.assertTrue(all(not any(c[0]=='spawn' for c in e.calls) for e in f.state.executors))
            self.assertEqual(len(f.state.rows),2,'Only pinned model and unrelated sentinel camera existed')

    def test_geometry_waiting_for_inflight_unaccepted_frame_remains_reconcilable_without_a_ledger_gap(self):
        from traffic_api.live_run_controller import LiveRunError
        with live_controller_fixture() as f:
            view=f.start();owner=view['run_id'];worker=f.state.workers[0]
            f.state.accept=False;worker.block_frame=True;waiting=Event()
            actual=f.controller._owners[owner].operation
            class ObservedLock:
                # Delegate every acquisition/release to the actual lock. This
                # synchronization spy schedules the race, never grants a lock.
                def acquire(self,*args,**kwargs):
                    if kwargs.get('blocking',True) is not False:waiting.set()
                    return actual.acquire(*args,**kwargs)
                def release(self):return actual.release()
            f.controller._owners[owner].operation=ObservedLock()
            r=frame_request(view,1,.25);geometry=geometry_request(view)
            with ThreadPoolExecutor(max_workers=2) as pool:
                frame=pool.submit(f.controller.submit_frame,owner,r)
                try:
                    self.assertTrue(worker.frame_wait.wait(2))
                    applying=pool.submit(f.controller.save_geometry,owner,geometry)
                    self.assertTrue(waiting.wait(2),'Geometry did not wait for the actual in-flight operation')
                finally:
                    worker.block_frame=False
                    if worker.held is not None:worker.emit_frame()
                    else:f.controller.close(timeout=2)
                with self.assertRaises(LiveRunError) as refused:frame.result(timeout=2)
                self.assertEqual((refused.exception.status_code,refused.exception.code),(503,'live_persistence_unavailable'))
                with self.assertRaises(LiveRunError) as deferred:applying.result(timeout=2)
                self.assertEqual((deferred.exception.status_code,deferred.exception.code),(429,'live_busy'))
            self.assertEqual(f.controller.get(owner)['state'],'tracking')
            self.assertEqual(worker.reset_count,1)
            f.state.accept=True;accepted=f.controller.submit_frame(owner,deepcopy(r))
            self.assertTrue(accepted['ingress']['accepted'])
            activation=f.controller.save_geometry(owner,geometry)
            self.assertEqual(activation['effective_after_sequence'],1);self.assertFalse(activation['reattached'])
            current=f.controller.get(owner);f.clock.advance()
            next_frame=f.controller.submit_frame(owner,frame_request(current,2,.5))
            self.assertEqual((next_frame['result']['sequence'],next_frame['result']['frame_id']),(2,1))
            base=f.root/'live-runs'/owner/'segments'
            old=[json.loads(line) for line in (base/view['segment']['segment_run_id']/'accepted-frames.ndjson').read_bytes().splitlines()]
            new=[json.loads(line) for line in (base/activation['segment_run_id']/'accepted-frames.ndjson').read_bytes().splitlines()]
            self.assertEqual([(x['sequence'],x['frame_id']) for x in old],[(1,1)])
            self.assertEqual([(x['sequence'],x['frame_id']) for x in new],[(2,1)])

    def test_valid_geometry_is_prospective_new_camera_config_session_and_empty_zero_is_not_setup_null(self):
        with live_controller_fixture() as f:
            old=f.start();owner=old['run_id'];f.controller.submit_frame(owner,frame_request(old,1,.25))
            proposal=geometry_request(old);bad=deepcopy(proposal);bad['counting_config']['end']=bad['counting_config']['start']
            commits=f.state.commits;self.assert_error('invalid_live_request',lambda:f.controller.save_geometry(owner,bad),422)
            self.assertEqual(f.state.commits,commits)
            ack=f.controller.save_geometry(owner,proposal);self.assertEqual(ack['effective_after_sequence'],1)
            self.assertEqual(ack['geometry_effective_frame_id'],1);self.assertEqual(ack['geometry_revision'],1)
            view=f.controller.get(owner)
            for key in ('segment_run_id','camera_id','session_id'):self.assertNotEqual(view['segment'][key],old['segment'][key])
            self.assertEqual(view['segment']['counts_state'],'configured')
            self.assertEqual((view['segment']['accepted_frames'],view['segment']['passages'],view['segment']['turns']),(0,0,0))
            self.assertTrue(f.controller.save_geometry(owner,deepcopy(proposal))['reattached'])
            changed=deepcopy(proposal);changed['counting_config']['deadband']=.02
            self.assert_error('live_operation_conflict',lambda:f.controller.save_geometry(owner,changed),409)
            self.assert_error('live_identity_conflict',lambda:f.controller.submit_frame(owner,frame_request(old,2,.5)),409)
            f.clock.advance();result=f.controller.submit_frame(owner,frame_request(view,2,.5))
            self.assertEqual((result['result']['sequence'],result['result']['frame_id']),(2,1))
            self.assertEqual(result['run']['segment']['accepted_frames'],1)
            self.assertIsNotNone(f.state.writers[-1].configs['counting_context'])
            self.assertIsNotNone(f.state.writers[-1].configs['turning_context'])
            self.assertTrue(f.sentinel.is_active)

    def test_lease_expiry_and_stop_during_startup_inference_and_geometry_never_reactivate_late_work(self):
        from traffic_api.live_run_controller import LiveRunError
        for stage in ('startup','frame','geometry','lease'):
            with self.subTest(stage=stage),live_controller_fixture() as f:
                f.state.block_start=stage=='startup'
                view=f.controller.start(start_request()) if stage=='startup' else f.start()
                owner=view['run_id'];worker=f.state.workers[0]
                with ThreadPoolExecutor(max_workers=2) as pool:
                    future=None
                    if stage=='startup':self.assertTrue(worker.stdout.read_wait.wait(2))
                    elif stage=='frame':
                        worker.block_frame=True;future=pool.submit(f.controller.submit_frame,owner,frame_request(view,1,.25))
                        self.assertTrue(worker.frame_wait.wait(2))
                    elif stage=='geometry':
                        f.state.block_geometry=True;future=pool.submit(f.controller.save_geometry,owner,geometry_request(view))
                        self.assertTrue(f.state.reset_entered.wait(2))
                    try:
                        if stage=='lease':
                            f.clock.advance(31);response=pool.submit(f.controller.get,owner).result(timeout=2)
                        else:response=pool.submit(f.controller.stop,owner,dict(schema_version=1,operation_id=uid(4020),reason='user_stop')).result(timeout=2)
                        self.assertIn(response['state'],('stopping','stopped','expired','failed'))
                        self.assertTrue(f.state.executors[0].stopped.wait(2))
                        cleanup=f.controller._owners[owner].cleanup
                        self.assertTrue(cleanup.acquire(timeout=2));cleanup.release()
                        closed=f.controller.close(timeout=2);self.assertTrue(closed['completed'])
                        if future:
                            with self.assertRaises(LiveRunError):future.result(timeout=2)
                        self.assertEqual(f.slot.snapshot(),())
                        self.assertEqual(f.controller.get(owner)['segment']['accepted_frames'],0)
                        self.assertEqual(len(f.state.kernels),1)
                        self.assert_error('live_identity_conflict',lambda:f.controller.renew_lease(owner,
                            dict(schema_version=1,source_epoch=view['source_epoch'])),409)
                    finally:worker.stdout.close();worker.stderr.close()

    def test_closed_segment_restart_retains_exact_jpeg_scope_hashes_and_refuses_unknown_or_bad_watermark(self):
        from traffic_api.models import AnalysisSession
        with live_controller_fixture() as f:
            old=f.start();owner=old['run_id'];f.controller.submit_frame(owner,frame_request(old,1,.25))
            ack=f.controller.save_geometry(owner,geometry_request(old));view=f.controller.get(owner)
            configured=view['segment']['segment_run_id']
            from traffic_api.live_run_controller import LiveRunError
            with self.assertRaises(LiveRunError) as active:f.controller.get_closed_segment(configured)
            self.assertEqual(active.exception.status_code,409)
            self.assertIn(active.exception.code,('live_segment_unavailable','live_integrity_conflict'))
            for sequence,media in ((2,.5),(3,.75),(4,1.)):
                f.clock.advance();f.controller.submit_frame(owner,frame_request(view,sequence,media))
            self.assertTrue(f.controller.close(timeout=2)['completed'])
            binding=f.controller.get_closed_segment(configured)
            self.assertEqual((binding['version'],binding['source_kind'],binding['clock_basis'],binding['capture_origin']),
                (2,'browser_live','server_receive_utc','automated_fixture'))
            self.assertEqual((binding['accepted_frames'],binding['geometry_revision'],binding['retention']),(3,1,None))
            self.assertFalse({'input_id','input_sha256','origin','origin_kind','first_pts','time_base_num'} & set(binding))
            frozen={p.relative_to(f.root).as_posix():p.read_bytes() for p in f.root.rglob('*') if p.is_file()}
            restarted=f.restart();self.assertEqual(restarted.get_closed_segment(configured),binding)
            self.assertEqual(restarted.resolve_closed_segment(configured,binding['run_manifest_sha256']),binding)
            scope=restarted.review_scope_closed(configured)
            self.assertEqual(scope.camera_ids,frozenset({UUID(binding['camera_id'])}))
            self.assertEqual(scope.session_ids,frozenset({UUID(binding['session_id'])}))
            page=restarted.list_closed_segments(limit=1);self.assertEqual(page['items'],[binding]);self.assertIsNone(page['next_cursor'])
            self.assert_error('invalid_live_cursor',lambda:restarted.list_closed_segments(limit=1,cursor=uid(4999)),422)
            self.assert_error('live_segment_unavailable',lambda:restarted.get_closed_segment(old['segment']['segment_run_id']),409)
            index=json.loads((f.root/'live-runs'/owner/'segments'/configured/'evidence-index.json').read_bytes())
            evidence=next(c['evidence'] for c in index['candidates'].values() if c['evidence'] is not None)
            track=next(t for t in f.state.tracks.values() if str(t.session_id)==binding['session_id'])
            image=restarted.closed_evidence(configured,str(track.id),evidence['evidence_id'])
            self.assertEqual(hashlib.sha256(image).hexdigest(),evidence['image_sha256'])
            self.assertEqual(image,jpeg(16,9))
            self.assertEqual(evidence['clock_basis'],'server_receive_utc');self.assertNotIn('source_time',evidence)
            self.assertEqual(len(f.state.kernels),1,'Cold discovery must not revive CPU inference')
            self.assertEqual({p.relative_to(f.root).as_posix():p.read_bytes() for p in f.root.rglob('*') if p.is_file()},frozen)
            row=f.state.rows[(AnalysisSession,UUID(binding['session_id']))];row.last_frame_id=2
            self.assert_error('live_watermark_conflict',lambda:restarted.get_closed_segment(configured),409)
            row.last_frame_id=3
            f.state.pending=1
            self.assert_error('live_watermark_conflict',lambda:restarted.get_closed_segment(configured),409)
            f.state.pending=0
            self.assertTrue(f.state.journals);self.assertTrue(all(j['closed'] for j in f.state.journals))
            from traffic_api.models import ModelVersion
            model=f.state.rows[(ModelVersion,UUID(binding['model_id']))];original_sha=model.weights_sha256
            model.weights_sha256='0'*64
            self.assert_error('live_integrity_conflict',lambda:restarted.get_closed_segment(configured),409)
            model.weights_sha256=original_sha

    def test_cold_public_resolver_opens_real_sqlite_journal_readonly_without_path_rewrite_or_file_mutation(self):
        import sqlite3
        from urllib.parse import quote,urlsplit,unquote
        from unittest.mock import patch
        with live_controller_fixture(real_journal=True) as f:
            view=f.start();owner=view['run_id']
            activation=f.controller.save_geometry(owner,geometry_request(view));view=f.controller.get(owner)
            segment=activation['segment_run_id']
            f.controller.submit_frame(owner,frame_request(view,1,.25))
            self.assertTrue(f.controller.close(timeout=2)['completed'])
            directory=f.root/'live-runs'/owner/'segments'/segment
            expected_journal=(directory/'journal.sqlite').resolve()
            manifest_sha=hashlib.sha256((directory/'manifest.json').read_bytes()).hexdigest()
            owned_journals={p.resolve() for p in f.root.rglob('journal.sqlite')}
            frozen={p.relative_to(f.root).as_posix():p.read_bytes() for p in f.root.rglob('*') if p.is_file()}
            real_connect=sqlite3.connect;opened=[]
            def readonly_connection(location,**options):
                # Delegate the EXACT product URI unchanged to real sqlite3 and
                # its already-installed audit guard. No synthetic connection,
                # URI rewrite or guard replacement is used in this regression.
                connection=real_connect(location,**options)
                try:
                    parsed=urlsplit(str(location));candidate=Path(unquote(parsed.path)).resolve()
                    self.assertEqual((parsed.scheme,parsed.netloc,parsed.query),('file','','mode=ro'))
                    self.assertIs(options.get('uri'),True);self.assertIn(candidate,owned_journals)
                    databases=connection.execute('PRAGMA database_list').fetchall()
                    main=next(row for row in databases if row[1]=='main')
                    self.assertEqual(Path(main[2]).resolve(),candidate)
                    with self.assertRaises(sqlite3.OperationalError) as denied:
                        connection.execute('INSERT INTO track_outbox(id) VALUES (1)')
                    self.assertEqual(denied.exception.sqlite_errorcode & 255,sqlite3.SQLITE_READONLY)
                    self.assertEqual(connection.execute('SELECT COUNT(*) FROM track_outbox').fetchone()[0],0)
                    opened.append((candidate,connection))
                    return connection
                except BaseException:
                    connection.close();raise
            with patch('traffic_api.live_run_controller.sqlite3.connect',side_effect=readonly_connection):
                cold=f.restart()
                binding=cold.resolve_closed_segment(segment,manifest_sha)
                self.assertEqual((binding['version'],binding['run_id'],binding['accepted_frames']),(2,segment,1))
                self.assertIn(expected_journal,[path for path,_ in opened])
                before=len(opened)
                self.assert_error('live_segment_unavailable',lambda:cold.get_closed_segment(uid(4997)),404)
                self.assertEqual(len(opened),before,'Foreign segment cannot select another journal path')
            for _,connection in opened:
                with self.assertRaises(sqlite3.ProgrammingError):connection.execute('SELECT 1')
            # mode=ro on a missing path must fail, never create a new database.
            missing=f.root/'missing journal never created.sqlite'
            self.assertFalse(missing.exists())
            with self.assertRaises(sqlite3.OperationalError):
                connection=real_connect('file:'+quote(missing.as_posix(),safe='/:')+'?mode=ro',uri=True)
                connection.close()
            self.assertFalse(missing.exists())
            self.assertEqual({p.relative_to(f.root).as_posix():p.read_bytes() for p in f.root.rglob('*') if p.is_file()},frozen)
            self.assertEqual(len(f.state.kernels),1,'Cold journal resolution cannot launch inference')

    def test_writer_success_does_not_release_shared_slot_without_matching_closed_pg_watermark(self):
        from threading import Lock
        from traffic_api.models import AnalysisSession
        from unittest.mock import patch
        with live_controller_fixture() as f:
            view=f.start();owner=view['run_id'];f.controller.submit_frame(owner,frame_request(view,1,.25))
            self.assertTrue(f.state.writers[-1].close()['completed'],'Inert writer reports its own completion')
            owned=f.controller._owners[owner];actual_cleanup=owned.cleanup;counter=Lock();attempts=[0]
            retry_attempts=[Event(),Event()];publishing=Event();release_publication=Event();blocked=[False]
            class ObservedCleanup:
                # Keep the real mutex. On the old nonblocking path, signal only
                # AFTER acquisition fails while publication still owns it.
                # A timed waiter signals before blocking, then waits normally.
                def acquire(self,*args,**kwargs):
                    with counter:attempts[0]+=1;number=attempts[0]
                    signal=retry_attempts[number-2] if 2<=number<=3 else None
                    nonblocking=kwargs.get('blocking') is False or bool(args and args[0] is False)
                    if signal is not None and not nonblocking:signal.set()
                    result=actual_cleanup.acquire(*args,**kwargs)
                    if signal is not None and nonblocking:signal.set()
                    return result
                def release(self):return actual_cleanup.release()
                def locked(self):return actual_cleanup.locked()
            owned.cleanup=ObservedCleanup();original_publish=f.controller._persist_owner
            def persist(current):
                if current is owned and current.cancel.is_set() and current.drain_state=='pending' and not blocked[0]:
                    blocked[0]=True;publishing.set()
                    if not release_publication.wait(3):raise AssertionError('Owned cleanup publication not released')
                return original_publish(current)
            with patch.object(f.controller,'_persist_owner',side_effect=persist), \
                    patch.object(f.slot,'release',wraps=f.slot.release) as released:
                try:
                    f.state.bad_watermark=True;result=f.controller.close(timeout=.05)
                    self.assertFalse(result['completed']);self.assertTrue(result['child_exited'])
                    self.assertIn(result['drain_state'],('pending','failed','unknown'))
                    self.assertTrue(publishing.wait(2));self.assertTrue(actual_cleanup.locked())
                    self.assertEqual(f.slot.snapshot(),(('live',owner,False),));self.assertEqual(released.call_count,0)
                    with self.assertRaises(protocol.AnalysisBusy):f.slot.acquire('file',uid(4998))
                    # Repair only the fake DB boundary; keep the first cleanup
                    # worker inside publication until BOTH retries reach it.
                    row=f.state.rows[(AnalysisSession,UUID(view['segment']['session_id']))]
                    row.last_frame_id=1;f.state.bad_watermark=False
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        retry=pool.submit(f.controller.close,timeout=2)
                        try:
                            self.assertTrue(retry_attempts[0].wait(2))
                            duplicate=pool.submit(f.controller.close,timeout=2)
                            self.assertTrue(retry_attempts[1].wait(2))
                        finally:release_publication.set()
                        second=retry.result(timeout=3);third=duplicate.result(timeout=3)
                    self.assertTrue(second['completed'],str(second));self.assertTrue(third['completed'],str(third))
                    self.assertEqual(f.slot.snapshot(),())
                    self.assertEqual(released.call_count,1,'Queued idempotent finisher must not release ownership twice')
                    self.assertEqual(released.call_args.kwargs,{'drained':True,'child_exited':True})
                finally:release_publication.set()


class LiveOrchestrationRouteTests(unittest.TestCase):
    def test_native_asgi_json_bounds_read_control_dependencies_private_headers_and_sanitized_errors(self):
        from fastapi import FastAPI,HTTPException,Request
        from fastapi.testclient import TestClient
        from sqlalchemy.exc import SQLAlchemyError
        from traffic_api.live_run_controller import LiveRunError
        from traffic_api.live_run_api import create_live_run_router,create_live_segment_router
        calls=[];dependencies=[]
        class Controller:
            failure=None
            def start(self,value):calls.append(('start',value));return {'TEST_ONLY':'route boundary'}
            def get(self,run):
                calls.append(('get',run))
                if self.failure:raise self.failure
                return {'TEST_ONLY':'route boundary'}
            def submit_frame(self,*args):calls.append(('frame',args));return {'TEST_ONLY':'route boundary'}
            def list_closed_segments(self,**kwargs):calls.append(('list',kwargs));return {'schema_version':1,'items':[],'next_cursor':None}
        controller=Controller()
        def guard(request,kind):
            dependencies.append(kind)
            if request.headers.get('origin') not in (None,'http://127.0.0.1:18086'):raise HTTPException(403,'Denied')
        def read(request:Request):guard(request,'read')
        def control(request:Request):guard(request,'control')
        app=FastAPI();app.include_router(create_live_run_router(controller=controller,require_read=read,require_control=control))
        app.include_router(create_live_segment_router(controller=controller,require_read=read))
        with TestClient(app,client=('127.0.0.1',12345)) as client:
            response=client.post('/api/prototype/live-runs',json=start_request())
            self.assertEqual(response.status_code,202);self.assertEqual(dependencies,['control'])
            before=len(calls)
            for raw,content_type in ((b'{"v":1,"v":2}','application/json'),(b'{"x":NaN}','application/json'),
                    (b'[]','application/json'),(b'{}','text/plain'),(b'X'*(16*1024+1),'application/json')):
                response=client.post('/api/prototype/live-runs',content=raw,headers={'Content-Type':content_type})
                self.assertEqual(response.status_code,422)
                self.assertEqual(response.headers['cache-control'],'private, no-store')
                self.assertEqual(response.headers['x-content-type-options'],'nosniff')
            self.assertEqual(len(calls),before)
            response=client.post(f'/api/prototype/live-runs/{uid(1)}/frames',content=b'X'*(2*1024*1024+1),
                headers={'Content-Type':'application/json'})
            self.assertEqual(response.status_code,413);self.assertEqual(response.json()['detail']['code'],'live_frame_too_large')
            self.assertEqual(len(calls),before)
            response=client.get('/api/prototype/live-segments?limit=1')
            self.assertEqual(response.status_code,200);self.assertEqual(dependencies[-1],'read')
            self.assertEqual(calls[-1],('list',{'limit':1,'cursor':None}))
            before=len(calls);self.assertEqual(client.get('/api/prototype/live-segments?limit=1&limit=2').status_code,422)
            self.assertEqual(client.get('/api/prototype/live-segments',headers={'Origin':'https://outside.invalid'}).status_code,403)
            self.assertEqual(len(calls),before)
            controller.failure=SQLAlchemyError('PRIVATE credential or path')
            response=client.get(f'/api/prototype/live-runs/{uid(1)}')
            self.assertEqual(response.status_code,503);self.assertNotIn('PRIVATE',response.text)
            self.assertEqual(response.json()['detail']['code'],'live_persistence_unavailable')
            self.assertEqual(response.headers['cache-control'],'private, no-store')
            self.assertEqual(response.headers['x-content-type-options'],'nosniff')
            before_calls=list(calls);before_dependencies=list(dependencies)
            for method in ('HEAD','PATCH'):
                response=client.request(method,'/api/prototype/live-segments')
                self.assertEqual(response.status_code,405)
                self.assertIn('GET',{value.strip() for value in response.headers['allow'].split(',')})
                self.assertEqual(response.headers['cache-control'],'private, no-store')
                self.assertEqual(response.headers['x-content-type-options'],'nosniff')
            self.assertEqual(calls,before_calls);self.assertEqual(dependencies,before_dependencies)
