"""Exercise the boundary between worker output, image polling and the local journal."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from uuid import uuid4

from traffic_api.analysis import AnalysisSupervisor
from traffic_api.live_uvh_preview import LivePreview
from traffic_api.live_uvh_store import LiveUVHStore, read_votes
from test_live_uvh_preview import frame, packet
from test_live_uvh_store import packet as stored_packet, wait_for


class HostTransportEdges(unittest.TestCase):
    def setUp(self):
        self.sid = str(uuid4())
        self.preview = LivePreview()
        self.preview.enabled = True
        self.preview.begin(self.sid)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = 20.0
        self.host = AnalysisSupervisor(__file__, __file__, __file__, 'test', folder.name, lambda: True,
                                       requested_engine='openvino', clock=lambda: self.clock,
                                       frame_ttl_seconds=1)
        self.host._live = self.preview
        self.host.preview_hz = 1
        self.host._session_id = self.sid
        self.host._desired_running = self.host._worker_ready = True
        self.proc = self.host._process = SimpleNamespace(poll=lambda: None, pid=1)

    def send(self, n, image=True):
        raw = frame(self.sid)
        raw['frame_id'] = n
        raw['source_time'].update(pts=n-1, relative_seconds=(n-1)/25)
        if not image:
            del raw['image_jpeg_base64']
            raw['preview_omitted'] = True
        checked = self.host._validate_frame(raw, self.sid)
        self.assertIsNotNone(checked)
        self.host._record_frame(self.proc, self.sid, checked)

    def test_omitted_images_cannot_refresh_stale_pixels_or_advance_image_cursor(self):
        received = []
        self.host._frame_consumer = received.append
        self.send(19)
        self.clock += .75
        self.send(20, False)
        self.assertTrue(self.host.latest(self.sid,19)['unchanged'])
        self.assertEqual(self.host.latest()['frame']['frame_id'], 19)
        self.clock += .26
        self.send(21, False)
        self.assertIsNone(self.host.latest()['frame'])
        self.send(22)
        self.assertEqual(self.host.latest()['frame']['frame_id'], 22)
        self.assertEqual([r['frame_id'] for r in received], [19,20,21,22])
        self.assertTrue(all('image_jpeg_base64' not in r for r in received))

    def test_dead_worker_or_unavailable_source_hides_previous_frame(self):
        self.send(19)
        self.preview.packet(packet(self.sid))
        self.assertTrue(self.host.live_classes()['updates'])
        for probe in (lambda: False, lambda: 1/0):
            self.host.source_available = probe
            self.assertIsNone(self.host.latest()['frame'])
            self.assertFalse(self.host.live_classes()['updates'])
        self.host.source_available = lambda: True
        self.proc.poll = lambda: 1
        self.assertFalse(self.host.live_classes()['updates'])
        self.assertFalse(self.host.latest()['frame'])

    def test_listener_failure_fences_final_result(self):
        def fail(_):
            raise IOError('simulated lost writer')
        self.host._frame_consumer = fail
        self.send(19)
        self.host._frame_consumer = lambda _: False
        self.send(20)
        self.preview.packet(dict(packet(self.sid), state='stopped', updates=[]))
        self.preview.finish()
        self.assertEqual(self.preview.last['error'], 'frame_writer_rejected')
        self.assertEqual(self.preview.last['metrics']['frame_errors'], 2)

    def test_duplicate_old_and_draining_frames_cannot_reenter_persistence(self):
        received = []
        self.host._frame_consumer = received.append
        for n in [19,20,20,18,21,22,21]:
            self.send(n)
        self.host._study_draining = self.proc, self.sid
        self.host._process = None
        self.send(23)
        self.assertEqual([row['frame_id'] for row in received],[19,20,21,22])
        self.assertEqual(self.preview.last_frame_id,22)
        self.assertEqual(self.preview.accepted_frames,4)

    def test_forward_vote_buffer_saturation_and_session_rotation(self):
        p = self.preview
        for n in range(1,13):
            p.packet(packet(self.sid,n,frame_id=n+18,elapsed_us=(n+17)*40000))
        self.assertEqual(len(p.waiting),8)
        self.assertEqual(p.rejected,4)
        for n in range(19,31):
            self.send(n)
        self.assertEqual(p.snapshot(True)['updates'][0]['revision'],12)
        self.assertFalse(p.waiting)
        p.finish()
        p.begin(str(uuid4()))
        p.packet(packet(self.sid,13))
        self.assertFalse(p.snapshot(True)['updates'])
        self.assertEqual(p.rejected,1)

    def test_retained_frame_boundary(self):
        for n in range(19,212):
            self.send(n,False)
        self.preview.packet(packet(self.sid))
        self.assertEqual(self.preview.rejected,1)
        self.preview.packet(packet(self.sid,2,frame_id=20,elapsed_us=760000))
        self.assertEqual(self.preview.snapshot(True)['updates'][0]['revision'],2)
        self.assertEqual(len(self.preview.frames),192)

    def test_delta_cursor_converges_after_eviction_epoch_and_reader_outage(self):
        p, s = self.preview, self.sid
        cursor = None
        observed = {}
        rng = random.Random(192512)
        for idx in range(1,1221):
            f = frame(s)
            f['frame_id'] = idx
            f['source_time'].update(relative_seconds=idx/25,epoch='a' if idx<=1110 else 'b')
            tid = s+':'+str(idx if idx<=900 else rng.randrange(1,1100))
            f['objects'][0]['track_id'] = tid
            p.frame(f)
            p.packet(packet(s,idx,frame_id=idx,track_id=tid,epoch=f['source_time']['epoch'],elapsed_us=idx*40000))
            if idx in (1,512,513,900,1110,1111,1220) or rng.randrange(17)==0:
                response = p.snapshot(True,after_session=s,after_revision=cursor)
                if not response['delta']:
                    observed.clear()
                for row in response['updates']:
                    observed.pop(row['track_id'],None)
                    observed[row['track_id']] = row['revision']
                observed = dict(list(observed.items())[-512:])
                expected = [(r['track_id'],r['revision']) for r in p.snapshot(True)['updates']]
                self.assertEqual(list(observed.items()),expected)
                cursor = response['revision']
                self.assertFalse(p.snapshot(True,totals_only=True)['updates'])
        self.assertEqual(p.rejected,0)
        for request in (0, cursor+1, -100, False, None):
            self.assertFalse(p.snapshot(True,after_session=s,after_revision=request)['delta'])

    def test_worker_scalar_boundary_matrix(self):
        for name, bad in {'inference_ms':[None,-1,True,float('nan'),float('inf'),10**600],
                          'inference_fps':[-1,False,[],10**600], 'frame_id':[-1,True,1.2],
                          'height':[0,-1,True], 'width':[0,False,'640'],
                          'objects':[None,{},[{}]*301],
                          'image_jpeg_base64':['','abcd','not a jpeg',True],
                          'timestamp':['','2026-01-01T00:00:00',123]}.items():
            for value in bad:
                with self.subTest(field=name,value=value):
                    self.assertIsNone(self.host._validate_frame(frame(self.sid) | {name:value},self.sid))
        self.assertIsNotNone(self.host._validate_frame(frame(self.sid),self.sid))

    def test_corrupted_vote_payloads_never_overwrite_last_good_label(self):
        self.send(19)
        p = self.preview
        p.packet(packet(self.sid))
        first = p.snapshot(True)['updates']
        n = 0
        for key, bad in {'track_id':[None,1,[],self.sid+':0','wrong:7'],
                         'epoch':['',None,'wrong','a'*257], 'study_class':['car','',False,None,{}],
                         'elapsed_us':[-1,1,True,None,2**63], 'revision':[True,0,-1,2**63,1.5],
                         'supporting_views':[None,False,0,1,2,129],
                         'reason':['a b','UPPER','a'*81,None,4]}.items():
            for value in bad:
                msg = packet(self.sid,2)
                msg['updates'][0][key] = value
                p.packet(msg)
                n += 1
                self.assertEqual(p.snapshot(True)['updates'],first)
        self.assertEqual(p.rejected,n)
        p.packet(packet(self.sid,2,study_class='HV'))
        self.assertEqual(p.snapshot(True)['updates'][0]['study_class'],'HV')


class JournalEdges(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'temp.sqlite3'
        self.store = LiveUVHStore(self.path,None,capacity=128)
        self.addCleanup(self.store.close)
        self.camera = str(uuid4())
        self.store.bind_camera(self.camera)
        self.store.open()

    def begin(self):
        sid = str(uuid4())
        self.store.begin(sid,'2'*64,'1'*64,'uvh26_live_query_aware_v1',{})
        return sid

    def finish(self,sid,revision,**kwargs):
        params = dict(rejected=0,state='stopped',error=None,revision=revision,metrics={})
        self.store.finish(sid,**(params | kwargs))
        wait_for(lambda:self.store.snapshot()['storage']['pending']==0)
        return read_votes(self.path,self.camera,sid,[(None,1)])

    def test_rollover_isolates_lost_votes_errors_and_empty_sessions(self):
        for label,changes in [('clean',{}),('rejection',dict(rejected=1)),('failure',dict(error='gpu_busy')),
                              ('lost',dict(revision=3)),('open',dict(state='running')),
                              ('errors',dict(metrics={'errors':1})),('clean',{})]:
            sid = self.begin()
            self.assertTrue(self.store.submit(stored_packet(sid,1,'HV')))
            params = dict(revision=1) | changes
            context, heads = self.finish(sid,**params)
            self.assertEqual(context['complete'],label=='clean',context)
            self.assertEqual(heads[1]['study_class'],'HV')
        sid = self.begin()
        context, heads = self.finish(sid,0)
        self.assertTrue(context['complete'])
        self.assertFalse(heads)

    def test_locked_journal_recovers_but_cannot_certify_dropped_update(self):
        sid = self.begin()
        wait_for(lambda:self.store.snapshot()['storage']['pending']==0)
        with closing(sqlite3.connect(self.path)) as other:
            other.execute('BEGIN IMMEDIATE')
            self.store.submit(stored_packet(sid,1,'LV'))
            wait_for(lambda:self.store.snapshot()['storage']['dropped']==1)
            other.rollback()
        self.store.submit(stored_packet(sid,2,'HV'))
        context, rows = self.finish(sid,2)
        self.assertFalse(context['complete'])
        self.assertEqual(context['dropped'],1)
        self.assertEqual(rows[1]['study_class'],'HV')

    def test_ambiguous_epoch_does_not_attach_latest_class(self):
        sid = self.begin()
        for rev,epoch in [(1,'one'),(2,'two')]:
            self.store.submit(stored_packet(sid,rev,'LV',epoch))
        context, heads = self.finish(sid,2)
        self.assertTrue(context['complete'])
        self.assertFalse(heads)

    def test_duplicate_global_revision_across_two_ids_invalidates_session(self):
        sid = self.begin()
        a = stored_packet(sid,1,'LV')
        b = deepcopy(a)
        b['updates'][0]['track_id'] = sid+':2'
        self.store.submit(a)
        self.store.submit(b)
        context,_ = self.finish(sid,1)
        self.assertFalse(context['complete'])
        self.assertEqual(context['error'],'revision_gap')

    def test_paged_read_of_sparse_unsorted_votes_ignores_identity_from_another_camera(self):
        sid = self.begin()
        order = list(range(1,2052))
        random.Random(4096).shuffle(order)
        for offset in range(0,len(order),50):
            msg = stored_packet(sid)
            msg['updates'] = [dict(stored_packet(sid, idx, 'HV' if idx%2 else 'LV')['updates'][0],
                                   track_id=sid+':'+str(idx)) for idx in order[offset:offset+50]]
            self.assertTrue(self.store.submit(msg))
        context,_ = self.finish(sid,len(order))
        self.assertTrue(context['complete'])
        keys = [(None,t) for t in order+order[:550]+[9999]]
        _,heads = read_votes(self.path,self.camera,sid,keys)
        self.assertEqual(len(heads),len(order))
        self.assertTrue(all(heads[n]['revision']==n for n in order))
        self.assertEqual(read_votes(self.path,str(uuid4()),sid,keys),(None,{}))
