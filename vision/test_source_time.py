"""Source-time, pacing, cancellation and malformed-media contract regressions."""
from datetime import datetime,timedelta,timezone
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import patch
import queue
import time
import unittest
import numpy as np
from source_time import PresentationClock,aware_origin
from worker import LatestFrameReader,WorkerError,run_worker

ORIGIN='2026-11-10T08:00:00+04:00'


class SourceTimeTests(unittest.TestCase):
    def test_origin_requires_timezone_and_preserves_instant(self):
        expected=datetime(2026,11,10,4,tzinfo=timezone.utc)
        self.assertEqual(aware_origin(ORIGIN),expected)
        self.assertEqual(aware_origin('2026-11-10T04:00:00Z'),expected)
        for bad in (None,False,17,'bad','2026-11-10T08:00:00',datetime(2026,1,1)):
            with self.subTest(value=bad),self.assertRaises(ValueError):aware_origin(bad)

    def test_nonzero_negative_pts_and_vfr_gaps_keep_original_elapsed_time(self):
        c=PresentationClock(ORIGIN)
        values=[c.observe(p,Fraction(1,1000)) for p in (-500,-470,-410,20)]
        self.assertEqual([v.relative_seconds for v in values],[0,.03,.09,.52])
        self.assertEqual(values[-1].timestamp,aware_origin(ORIGIN)+timedelta(seconds=.52))
        self.assertEqual(values[0].time_base,'1/1000')

    def test_timebase_change_is_compared_as_presentation_time(self):
        c=PresentationClock(ORIGIN)
        c.observe(100,Fraction(1,100))
        self.assertEqual(c.observe(1100,Fraction(1,1000)).relative_seconds,.1)
        with self.assertRaisesRegex(ValueError,'strictly increasing'):c.observe(105,Fraction(1,100))

    def test_bad_pts_and_bases_fail_without_advancing_clock(self):
        for bad_pts in (None,True,1.5,float('nan'),float('inf'),'1'):
            with self.subTest(pts=bad_pts),self.assertRaises(ValueError):PresentationClock(ORIGIN).observe(bad_pts,Fraction(1,25))
        for base in (None,False,0,-1,.04,float('nan'),'1/25'):
            with self.subTest(base=base),self.assertRaises(ValueError):PresentationClock(ORIGIN).observe(1,base)
        c=PresentationClock(ORIGIN);c.observe(1,Fraction(1,25))
        for pts in (1,0,-1):
            with self.assertRaisesRegex(ValueError,'strictly increasing'):c.observe(pts,Fraction(1,25))
        self.assertEqual(c.observe(2,Fraction(1,25)).relative_seconds,.04)

    def test_overflow_and_datetime_precision_collision_are_explicit(self):
        c=PresentationClock(ORIGIN);c.observe(0,Fraction(1,25))
        with self.assertRaisesRegex(ValueError,'range'):c.observe(10**1000,Fraction(1,25))
        c=PresentationClock(ORIGIN);c.observe(0,Fraction(1,10**9))
        with self.assertRaisesRegex(ValueError,'precision'):c.observe(1,Fraction(1,10**9))

    def test_offline_requires_origin_and_live_rejects_file_flags_before_runtime(self):
        with self.assertRaises(WorkerError):LatestFrameReader('unused',offline=True)
        for values in ({'offline_origin':ORIGIN},{'offline_realtime':True}):
            with self.assertRaises(WorkerError):LatestFrameReader('unused',offline=False,**values)

    def reader(self,pts,*,delay=0.,realtime=False):
        stream=SimpleNamespace(thread_type=None)
        class Frame:
            time_base=Fraction(1,1000)
            def __init__(self,p):self.pts=p
            def to_ndarray(self,format):return np.zeros((2,2,3),np.uint8)
        class Container:
            streams=SimpleNamespace(video=[stream])
            def __enter__(self):return self
            def __exit__(self,*_):return False
            def decode(self,_stream):
                for p in pts:
                    if delay:time.sleep(delay)
                    yield Frame(p)
        av=SimpleNamespace(open=lambda *a,**k:Container())
        return LatestFrameReader('fake-file',offline=True,av_module=av,offline_origin=ORIGIN,offline_realtime=realtime)

    def collect(self,reader):
        reader.start();items=[];deadline=time.perf_counter()+3
        try:
            while time.perf_counter()<deadline:
                try:items.append(reader.frames.get(timeout=.02))
                except queue.Empty:
                    if reader.ended.is_set():break
            self.assertTrue(reader.ended.is_set())
        finally:reader.close()
        self.assertFalse(reader.thread.is_alive())
        return items

    def test_same_pts_with_different_decode_delays_has_exact_same_event_time(self):
        output=[]
        for delay in (0.,.015):
            reader=self.reader([500,530,610,630],delay=delay)
            frames=self.collect(reader)
            self.assertTrue(reader.errors.empty())
            output.append([(f.frame_id,f.timestamp,f.source_time) for f in frames])
            self.assertEqual(reader.metrics(),{'source_frames_decoded':4,'frames_replaced':0})
        self.assertEqual(output[0],output[1])

    def test_missing_or_backward_pts_reports_incomplete_reader_not_synthesis(self):
        for pts in ([0,None],[20,20],[20,10]):
            reader=self.reader(pts)
            frames=self.collect(reader)
            self.assertEqual(len(frames),1)
            self.assertIsInstance(reader.errors.get_nowait(),ValueError)

    def test_realtime_wait_uses_original_offsets_and_preserves_frames(self):
        reader=self.reader([900,950,1000],realtime=True)
        start=time.perf_counter();frames=self.collect(reader);elapsed=time.perf_counter()-start
        self.assertEqual([f.source_time['relative_seconds'] for f in frames],[0,.05,.1])
        self.assertGreaterEqual(elapsed,.09)
        self.assertLess(elapsed,1.)

    def test_stop_interrupts_long_source_gap(self):
        reader=self.reader([0,60000],realtime=True)
        reader.start();reader.frames.get(timeout=1)
        before=time.perf_counter();reader.close()
        self.assertLess(time.perf_counter()-before,.5)
        self.assertFalse(reader.thread.is_alive())
        self.assertTrue(reader.frames.empty())


if __name__=='__main__':unittest.main()
