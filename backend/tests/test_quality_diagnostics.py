import copy
from datetime import datetime,timedelta,timezone
import unittest
from traffic_api.quality_diagnostics import QualityDiagnostics
from test_turning_engine import config,box

def frame(number,point=(.5,.5),*,sid='source',identity='source:1',label='car',confirmed=True):
    return {'session_id':sid,'frame_id':number,'timestamp':(datetime(2026,1,1,tzinfo=timezone.utc)+timedelta(seconds=number/10)).isoformat(),
        'objects':[{'track_id':identity,'label':label,'box':box(*point),'confirmed':confirmed}],
        'tracking':{'ended_ids':[]}}

class QualityDiagnosticTests(unittest.TestCase):
    def test_model_pair_matches_engine_without_modifying_source_or_configuration(self):
        cfg=config();before=copy.deepcopy(cfg);q=QualityDiagnostics(cfg)
        for n,y in enumerate([.1,.1,.3,.3,.5,.7,.9,.9],1):
            data=frame(n,(.5,y));saved=copy.deepcopy(data);q.observe(data);self.assertEqual(data,saved)
        first=q.finish();self.assertEqual(q.finish(),first)
        self.assertEqual(first['counters']['model_completed_through'],1)
        self.assertEqual(first['counters']['model_completed_movements'],1)
        self.assertEqual(cfg,before)

    def test_replay_does_not_inflate_geometry_or_observation_counters(self):
        q=QualityDiagnostics();q.observe(frame(1));q.observe(frame(1))
        self.assertEqual(q.snapshot()['counters']['observations'],1)
        self.assertEqual(q.snapshot()['counters']['replayed_frames_ignored'],1)

    def test_edge_proxy_sample_cap_and_track_capacity_are_explicit(self):
        q=QualityDiagnostics(max_tracks=2,max_samples=1)
        for n in range(1,5):
            data=frame(n,identity=f'source:{n}');data['objects'][0]['box']=[0,.1,.2,.3];q.observe(data)
        result=q.finish()
        self.assertEqual(result['counters']['edge_touch_observation'],4)
        self.assertEqual(result['counters']['track_capacity_evictions'],2)
        self.assertGreater(result['counters']['samples_not_retained'],0)
        self.assertEqual(len(result['samples']),1)

    def test_endpoint_gap_and_label_transitions_are_diagnostics_only(self):
        q=QualityDiagnostics(config())
        q.observe(frame(1,(.35,.2)))
        data=frame(2,(.35,.2),label='truck');data['timestamp']='2026-01-01T00:00:02Z';q.observe(data)
        c=q.snapshot()['counters']
        self.assertGreater(c['endpoint_proximity_observation'],0)
        self.assertEqual(c['label_transition'],1);self.assertEqual(c['continuity_gap_transition'],1)

    def test_pending_path_eof_and_ended_ids_accounted_without_missed_vehicle_claim(self):
        for ended in (False,True):
            q=QualityDiagnostics(config())
            for n,y in enumerate([.1,.1,.3,.3],1):q.observe(frame(n,(.5,y)))
            if ended:
                data=frame(5);data['objects']=[];data['tracking']['ended_ids']=['source:1'];q.observe(data)
            result=q.finish();reason='track_end' if ended else 'eof'
            self.assertEqual(result['counters']['incomplete_geometry_'+reason],1)
            self.assertEqual(result['active_tracks'],0)
            self.assertNotIn('missed_vehicles',result['counters'])

    def test_invalid_frame_is_rejected_before_counters_or_watermark_change(self):
        q=QualityDiagnostics();before=q.snapshot()
        for bad in ([0,0,float('nan'),1],[.5,.1,.4,.3],[False,0,1,1]):
            data=frame(1);data['objects'][0]['box']=bad
            with self.assertRaises(ValueError):q.observe(data)
            self.assertEqual(q.snapshot(),before)
        q.observe(frame(1));self.assertEqual(q.snapshot()['counters']['frames'],1)

    def test_session_scopes_and_bounded_session_limit(self):
        q=QualityDiagnostics()
        for n in range(8):q.observe(frame(1,sid=str(n),identity=1))
        self.assertEqual(q.snapshot()['active_tracks'],8)
        with self.assertRaises(ValueError):q.observe(frame(1,sid='ninth'))

    def test_invalid_object_and_tracking_shapes_fail_before_state_changes(self):
        for bad in (None,False,17,[],{},'object'):
            q=QualityDiagnostics();data=frame(1);data['objects']=[bad]
            with self.subTest(object=bad),self.assertRaises(ValueError):q.observe(data)
            self.assertEqual(q.snapshot()['counters'],{})
        for bad in (False,[],17,'tracking'):
            q=QualityDiagnostics();data=frame(1);data['tracking']=bad
            with self.subTest(tracking=bad),self.assertRaises(ValueError):q.observe(data)
            self.assertEqual(q.snapshot()['counters'],{})

    def test_finish_seals_inputs_and_bad_capacities_fail(self):
        for params in ({'max_tracks':0},{'max_samples':True},{'edge_margin':float('inf')}):
            with self.assertRaises(ValueError):QualityDiagnostics(**params)
        q=QualityDiagnostics();q.finish()
        with self.assertRaises(ValueError):q.observe(frame(1))

if __name__=='__main__':unittest.main()
