"""No clock sleeps or GPU required. Test the handoff at source-time boundaries."""
import os
import unittest
from unittest.mock import patch

import numpy as np

from vision.live_uvh import LiveUVH
from vision.review_sampler import ReviewSampler
from vision.test_live_uvh import SID, BOX, metadata
from worker import LatestFrameReader, WorkerError


class SamplingTests(unittest.TestCase):
    def setUp(self):
        self.sampler = ReviewSampler()
        self.packet = np.zeros((2, 2, 3), dtype=np.uint8)

    def worker(self, emitter=lambda _: None):
        with patch.dict(os.environ, {'TRAFFIC_UVH_REVIEW_PATH':'review.ndjson',
                                     'TRAFFIC_EVIDENCE_REVIEW':'1'}, clear=True), patch('vision.live_uvh._Cuda'):
            live = LiveUVH('.', SID, emitter, simulate_live=True)
        live.ready.set()
        return live

    def submit(self, live, ms, labels, *, epoch='test', invalid=False):
        m = metadata(0, epoch=epoch)
        m['frame_id'] = ms+1
        m['source_time']['relative_seconds'] = ms/1000
        m['objects'] = [dict(m['objects'][0], track_id=f'{SID}:{k}', label=name, detector_label=name)
                        for k,name in labels.items()]
        bgr = self.packet + (ms % 256)
        live.submit_frame(bgr[:1] if invalid else bgr, m)

    def hold(self, live, *, first=112320):
        self.submit(live,first-40,{1:'truck', 2:'bus', 3:'car'})
        live._pending = None  # consumed during the preceding bucket
        self.submit(live,first,{2:'bus', 3:'car'})
        self.assertIsNotNone(live._sampler.deadline)
        self.assertEqual(live._pending.deferred_from,first+1)
        return live._pending

    def test_next_frame_restores_heavy_without_losing_any_vehicle(self):
        packets=[]
        live = self.worker(packets.append)
        earlier = self.hold(live)
        self.submit(live,112360,{1:'truck',2:'bus',3:'car'})
        sample = live._pending
        self.assertEqual((sample.frame_id, sample.elapsed_us), (112361, 112360000))
        self.assertEqual(sample.pixels, (self.packet+(112360%256)).tobytes())
        self.assertEqual(sample.admitted, earlier.admitted)
        self.assertEqual(set(sample.objects),{1,2,3})
        self.assertEqual((live.metrics['sampled'], live.metrics['dropped']), (2,0))
        live._send('running', [{}]*52, sample=sample)
        self.assertEqual(packets[0]['review_sample'], [112361,112321])
        self.assertNotIn('review_sample',packets[1])
        self.assertIsNone(live._sampler.deadline)

    def test_missing_competitor_or_heavy_family_change_preserves_first(self):
        for labels in ({1:'truck',2:'bus'}, {1:'truck',2:'car',3:'car'},
                       {1:'car',2:'bus',3:'car'}, {2:'bus',3:'car'}, {}):
            live = self.worker()
            original = self.hold(live)
            self.submit(live,112360,labels)
            self.assertIs(live._pending,original)
            self.assertIsNone(live._sampler.deadline)
            self.assertEqual(live.metrics['dropped'],0)

    def test_invalid_second_image_cannot_erase_held_sample(self):
        live = self.worker()
        original = self.hold(live)
        self.submit(live,112360,{1:'truck',2:'bus',3:'car'},invalid=True)
        self.assertIs(live._pending, original)
        self.assertEqual(live.metrics['dropped'],0)

    def test_deadline_or_third_frame_cannot_resample(self):
        for late in [False, True]:
            live = self.worker()
            original = self.hold(live, first=100)
            if late:
                live._sampler.deadline = 0.
            else:
                self.submit(live,140,{2:'bus',3:'car'})
            self.submit(live,180,{1:'truck',2:'bus',3:'car'})
            self.assertIs(live._pending,original)
            self.assertEqual(live.metrics['sampled'],2)

    def test_epoch_reset_or_overload_never_combines_evidence(self):
        for epoch in ['different','test']:
            live = self.worker()
            self.hold(live)
            self.submit(live,112400,{1:'truck', 2:'bus', 3:'car'},epoch=epoch)
            self.assertEqual(live._pending.epoch,epoch)
            self.assertIsNone(live._pending.deferred_from)
            self.assertEqual(live.metrics['dropped'],1)

    def test_close_drains_one_held_sample_without_a_following_frame(self):
        live = self.worker()
        self.hold(live)
        live._stop.set()
        live._detector.predict.return_value = []
        live._consume()
        self.assertEqual(live.metrics['scored'],1)
        self.assertEqual(live._detector.predict.call_args.args[0].frame_id,112321)

    def test_late_first_frame_or_stale_predecessor_never_waits(self):
        for prev, current in ((80,140),(0,120)):
            self.sampler.observe(prev*1000,{1:('truck',BOX)},False,None,0.)
            self.sampler.observe(current*1000,{2:('car',BOX)},False,None,.01)
            self.assertIsNone(self.sampler.deadline)

    def test_buffer_is_bounded_and_simulator_only(self):
        from worker import DecodedFrame
        with self.assertRaises(WorkerError):
            LatestFrameReader('x',offline=False,review_buffer=True)
        for size in [1,2]:
            r=LatestFrameReader('x',offline=False,simulate_live=True,review_buffer=size==2)
            for fid in range(1,6):
                r._publish(DecodedFrame(fid,None,None,None,None))
            self.assertEqual(r.metrics(),dict(source_frames_decoded=5,frames_replaced=5-size))
            self.assertEqual([r.frames.get_nowait().frame_id for _ in range(size)],list(range(6-size,6)))
