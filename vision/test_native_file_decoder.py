"""Actual native-adapter algorithm with inert process/pipes; no native launch.

Literal 1x1 BGR bytes/checksums are independent answers. Native codec viability
and OS child cleanup remain ROOT integration evidence, not these fake boundaries.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import io
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import native_file_decoder as decoder
from source_time import PresentationClock
from worker import LatestFrameReader

PIXELS=(b'\x01\x02\x03',b'\x04\x05\x06',b'\x07\x08\x09',b'\x0a\x0b\x0c')
# Seed0: sum(bytes), sum(cumulative sums) => (6,10),(15,28),(24,46),(33,64).
CHECKSUMS=('000A0006','001C000F','002E0018','00400021')
PREFIX='[Parsed_showinfo_1 @ 00000001] '


def metadata(pts=(500,530,610,630),*,checksums=None,indices=None,base='1/1000',sizes=None):
    checksums=CHECKSUMS if checksums is None else checksums
    indices=range(len(pts)) if indices is None else indices
    sizes=['1x1']*len(pts) if sizes is None else sizes
    result=PREFIX+'config in time_base: '+base+', frame_rate: 25/1\n'
    for index,stamp,checksum,size in zip(indices,pts,checksums,sizes):
        # pts_time is deliberately unhelpful: only integer native pts/base is authoritative.
        result+=PREFIX+f'n: {index:3} pts: {stamp} pts_time:99.0 duration: 1 duration_time:0.001 fmt:bgr24 cl:unspecified sar:1/1 s:{size} i:P iskey:1 type:I checksum:{checksum} plane_checksum:[{checksum}] mean:[0] stdev:[0.0]\n'
    return result.encode('ascii')


class InertProcess:
    def __init__(self,raw,stderr,*,returncode=0,kill_required=False):
        self.stdin=io.BytesIO();self.stdout=io.BytesIO(raw);self.stderr=io.BytesIO(stderr)
        self.returncode=None;self.final_returncode=returncode;self.kill_required=kill_required
        self.terminated=False;self.killed=False;self.wait_timeouts=[];self.pid=987654
    def poll(self):return self.returncode
    def wait(self,timeout=None):
        self.wait_timeouts.append(timeout)
        if self.kill_required and not self.killed:raise subprocess.TimeoutExpired('inert-native',timeout)
        self.returncode=-9 if self.killed else self.final_returncode
        return self.returncode
    def terminate(self):self.terminated=True
    def kill(self):self.killed=True


class NativeFileDecoderTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory(prefix='native-decoder-contract-')
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name).resolve()
        self.executable=self.root/'ffmpeg.exe';self.executable.write_bytes(b'INERT TEST_ONLY executable boundary')
        self.source=self.root/'finite-input.mp4';self.source.write_bytes(b'INERT TEST_ONLY media boundary')

    def module(self,**changes):
        values=dict(ffmpeg=self.executable,ffmpeg_sha256=hashlib.sha256(self.executable.read_bytes()).hexdigest(),
            source=self.source,source_sha256=hashlib.sha256(self.source.read_bytes()).hexdigest())
        values.update(changes)
        return decoder.NativeFileModule(**values)

    @contextmanager
    def process(self,raw=None,stderr=None,**kwargs):
        child=InertProcess(b''.join(PIXELS) if raw is None else raw,metadata() if stderr is None else stderr,**kwargs)
        with patch.object(decoder.subprocess,'Popen',return_value=child) as spawn:
            yield child,spawn

    def collect(self,module):
        with module.open(str(self.source),mode='r',options={},timeout=(5,5)) as container:
            frames=list(container.decode(container.streams.video[0]))
        return frames,container

    def test_literal_file_only_argv_and_pipe_stdin_eof_are_exact(self):
        expected=[str(self.executable),'-nostdin','-hide_banner','-loglevel','info','-nostats',
            '-xerror','-hwaccel','none','-threads','1','-filter_threads','1','-protocol_whitelist','file,pipe',
            '-copyts','-noautorotate','-i',str(self.source),'-map','0:v:0','-an','-sn','-dn',
            '-vf','format=bgr24,showinfo','-fps_mode','passthrough','-threads','1','-f','rawvideo','-pix_fmt','bgr24','pipe:1']
        self.assertEqual(decoder.build_ffmpeg_argv(self.executable,self.source),expected)
        with self.process() as (child,spawn):
            self.collect(self.module())
            self.assertTrue(child.stdin.closed,'PIPE stdin must immediately receive EOF, never NUL')
            args,kwargs=spawn.call_args
            self.assertEqual(list(args[0]),expected)
            self.assertIs(kwargs['stdin'],subprocess.PIPE)
            self.assertIs(kwargs['stdout'],subprocess.PIPE);self.assertIs(kwargs['stderr'],subprocess.PIPE)
            self.assertFalse(kwargs.get('shell',False))
            self.assertFalse(kwargs.get('text',False))

    def test_seed0_pixels_nonzero_vfr_pts_and_rational_base_survive_without_fps_synthesis(self):
        with self.process() as (child,spawn):
            module=self.module();frames,container=self.collect(module)
            self.assertEqual([frame.pts for frame in frames],[500,530,610,630])
            self.assertEqual([frame.time_base for frame in frames],[Fraction(1,1000)]*4)
            for frame,raw in zip(frames,PIXELS):
                array=frame.to_ndarray(format='bgr24')
                self.assertEqual(array.shape,(1,1,3));self.assertEqual(array.dtype.name,'uint8')
                self.assertEqual(array.tobytes(),raw)
            clock=PresentationClock('2026-11-09T08:00:00Z')
            stamps=[clock.observe(frame.pts,frame.time_base) for frame in frames]
            self.assertEqual([stamp.relative_seconds for stamp in stamps],[0,.03,.11,.13])
            self.assertEqual(stamps[-1].timestamp,datetime(2026,11,9,8,0,0,130000,tzinfo=timezone.utc))
            self.assertEqual(clock.observation_anchor('synthetic')['anchor_pts'],500)
            self.assertEqual(container.result['paired_frames'],4)
            self.assertTrue(container.result['natural_eof']);self.assertFalse(container.result['cancelled'])
            self.assertEqual(container.result['returncode'],0)
            self.assertEqual(container.close(),container.result)
            self.assertIsNone(module.close_all());self.assertIsNone(module.close_all())

    def test_real_offline_reader_publishes_every_pair_and_original_first_decode_anchor(self):
        with self.process():
            module=self.module()
            reader=LatestFrameReader(str(self.source),offline=True,av_module=module,
                offline_origin='2026-11-09T08:00:00Z',source_epoch='synthetic-reader')
            reader.start()
            try:
                received=[reader.frames.get(timeout=3) for _ in range(4)]
                self.assertEqual([frame.frame_id for frame in received],[1,2,3,4])
                self.assertEqual([frame.bgr.tobytes() for frame in received],list(PIXELS))
                self.assertEqual([frame.source_time['pts'] for frame in received],[500,530,610,630])
                self.assertTrue(all(frame.source_time['observation_anchor']['anchor_pts']==500 for frame in received))
                self.assertEqual(received[-1].timestamp,datetime(2026,11,9,8,0,0,130000,tzinfo=timezone.utc))
                self.assertEqual(reader.metrics(),{'source_frames_decoded':4,'frames_replaced':0})
                self.assertTrue(reader.ended.wait(3),'Finite native pairs did not reach natural EOF')
            finally:
                module.close_all();reader.close()
            self.assertFalse(reader.thread.is_alive())
            self.assertTrue(reader.errors.empty())

    def test_bad_hash_input_mode_or_options_never_launch_a_native_child(self):
        with patch.object(decoder.subprocess,'Popen') as spawn:
            for key in ('ffmpeg_sha256','source_sha256'):
                with self.subTest(pin=key),self.assertRaises(decoder.NativeDecodeError):self.module(**{key:'0'*64})
            module=self.module()
            for source,kwargs in ((str(self.source),{'mode':'w'}),(str(self.source),{'options':{'seek':'1'}}),
                    (str(self.source),{'options':{'protocol_whitelist':'file,http','enable_drefs':'0'}}),
                    (str(self.source),{'options':{'protocol_whitelist':'file','enable_drefs':'1'}}),
                    ('https://example.invalid/video.mp4',{}),(str(self.root/'other.mp4'),{})):
                with self.subTest(source=source,kwargs=kwargs),self.assertRaises((decoder.NativeDecodeError,FileNotFoundError)):
                    module.open(source,**kwargs)
            spawn.assert_not_called()

    def test_checksum_metadata_order_and_native_clock_fail_closed(self):
        variants=[metadata(checksums=['000D0007',*CHECKSUMS[1:]]),  # Seed1 would produce this for first pixel.
            metadata(indices=[1,0,2,3]),metadata(pts=[500,500,610,630]),
            metadata(pts=[500,490,610,630]),metadata(pts=['NOPTS',530,610,630]),
            metadata(base='0/1'),metadata().replace(b'fmt:bgr24',b'fmt:yuv420p',1),
            metadata(sizes=['1x1','2x1','1x1','1x1']),
            metadata(sizes=['999999x999999']*4),
            b'displaymatrix: rotation of 90.00 degrees\n'+metadata(),
            metadata().replace((PREFIX+'n:   1').encode(),
                (PREFIX+'config in time_base: 1/90000, frame_rate: 25/1\n'+PREFIX+'n:   1').encode()),
            b'x'*65537+b'\n'+metadata()]
        for index,stderr in enumerate(variants):
            with self.subTest(index=index),self.process(stderr=stderr):
                with self.assertRaises(decoder.NativeDecodeError):self.collect(self.module())

    def test_partial_raw_extra_metadata_extra_pixels_and_nonzero_exit_are_not_clean_eof(self):
        variants=[(PIXELS[0][:2],metadata(pts=[500])),(b'',metadata(pts=[500])),
            (PIXELS[0]+b'\x01',metadata(pts=[500])),(b''.join(PIXELS),metadata(pts=[500,530,610]))]
        for index,(raw,stderr) in enumerate(variants):
            with self.subTest(index=index),self.process(raw=raw,stderr=stderr):
                with self.assertRaises(decoder.NativeDecodeError):self.collect(self.module())
        with self.process(returncode=7):
            with self.assertRaises(decoder.NativeDecodeError):self.collect(self.module())
        with self.process(raw=b'',stderr=b'No video stream\n',returncode=1):
            with self.assertRaises(decoder.NativeDecodeError):self.collect(self.module())

    def test_deliberate_cap_close_is_idempotent_cancellation_not_natural_eof(self):
        lookahead=threading.Event()
        stderr=metadata(pts=[500+index*30 for index in range(20)],checksums=CHECKSUMS*5)
        class ObservedMetadata(io.BytesIO):
            def readline(self,*args):
                line=super().readline(*args)
                if b'n:   5 ' in line:lookahead.set()
                return line
        with self.process(raw=b''.join(PIXELS)*5,stderr=stderr) as (child,spawn):
            child.stderr=ObservedMetadata(stderr)
            module=self.module();container=module.open(str(self.source))
            iterator=container.decode(container.streams.video[0])
            first=next(iterator)
            self.assertEqual((first.pts,first.to_ndarray(format='bgr24').tobytes()),(500,PIXELS[0]))
            self.assertTrue(lookahead.wait(2),'Metadata pump did not reach the controlled backpressure boundary')
            result=container.close();again=container.close()
            self.assertEqual(result,again)
            self.assertEqual(result['paired_frames'],1)
            self.assertTrue(result['cancelled']);self.assertFalse(result['natural_eof'])
            self.assertIs(type(result['lookahead_metadata']),int)
            self.assertGreaterEqual(result['lookahead_metadata'],4,'Queued lookahead must be recorded on cap')
            self.assertTrue(child.terminated or child.killed)
            self.assertTrue(all(timeout is not None and 0<=timeout<=.5 for timeout in child.wait_timeouts))
            iterator.close();module.close_all()

    def test_metadata_and_raw_pair_share_one_deadline_not_a_fresh_wait_per_pipe(self):
        with self.process() as (child,spawn):
            module=self.module();container=module.open(str(self.source))
            # Start pair at0; metadata is available at4; raw at6 must exceed
            # that SAME5-second budget. No real timeout or sleep is performed.
            ticks=iter((0.,4.,6.))
            def monotonic():return next(ticks,6.)
            with patch.object(decoder.time,'monotonic',side_effect=monotonic):
                with self.assertRaisesRegex(decoder.NativeDecodeError,'pairing timed out'):
                    with container:list(container.decode(container.streams.video[0]))
            self.assertFalse(container.result['natural_eof'])
            self.assertFalse(container.result['cancelled'],'A pairing failure must not be labelled a deliberate cap')
            module.close_all()

    def test_close_escalates_only_owned_child_with_bounded_wait_after_terminate_timeout(self):
        with self.process(kill_required=True) as (child,spawn):
            module=self.module();container=module.open(str(self.source))
            iterator=container.decode(container.streams.video[0]);next(iterator)
            result=container.close()
            self.assertTrue(child.terminated);self.assertTrue(child.killed)
            self.assertTrue(result['cancelled']);self.assertFalse(result['natural_eof'])
            self.assertEqual(result['returncode'],-9)
            self.assertTrue(child.wait_timeouts)
            self.assertTrue(all(timeout is not None and 0<=timeout<=.5 for timeout in child.wait_timeouts))
            iterator.close();module.close_all()

    def test_thread_start_failure_is_sanitized_and_closes_every_owned_pipe_without_leaking_thread(self):
        attempted=[]
        def denied_start(thread):
            attempted.append(thread)
            raise RuntimeError('inert-start-denied detail must not leak')
        with self.process() as (child,spawn),patch.object(decoder.threading.Thread,'start',new=denied_start):
            module=self.module()
            with self.assertRaisesRegex(decoder.NativeDecodeError,'^Native decoder startup failed: RuntimeError$') as caught:
                module.open(str(self.source))
            self.assertNotIn('inert-start-denied',str(caught.exception))
            self.assertEqual(len(attempted),1)
            self.assertTrue(all(not thread.is_alive() for thread in attempted))
            self.assertTrue(child.stdin.closed);self.assertTrue(child.stdout.closed);self.assertTrue(child.stderr.closed)
            self.assertTrue(child.terminated or child.killed)
            self.assertIsNotNone(child.poll(),'Startup failure left its owned child running')
            self.assertTrue(child.wait_timeouts)
            self.assertTrue(all(timeout is not None and 0<=timeout<=.5 for timeout in child.wait_timeouts))
            self.assertIsNone(module.close_all())
