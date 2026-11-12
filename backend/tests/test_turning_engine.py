"""Observed route geometry, delayed confirmations and repeat traversal tests."""
from copy import deepcopy
from datetime import datetime,timedelta,timezone
import unittest

from traffic_api.turning_engine import advance,config_sha256,prepare,validate_config

T0=datetime(2026,11,10,7,tzinfo=timezone.utc)

def config():
    approaches=[{'key':key,'label':key.title()+' road','start':start,'end':end,'enter_direction':direction}
        for key,start,end,direction in [
            ('north',[.35,.2],[.65,.2],'negative_to_positive'),
            ('east',[.8,.35],[.8,.65],'negative_to_positive'),
            ('south',[.35,.8],[.65,.8],'positive_to_negative'),
            ('west',[.2,.35],[.2,.65],'positive_to_negative')]]
    keys=['north','east','south','west']
    return {'version':1,'algorithm':'ordered_approaches_v1','anchor':'bottom_center','timezone_name':'Asia/Dubai',
        'deadband':.01,'stable_observations':2,'max_gap_seconds':.5,'max_traversal_seconds':120.,
        'eligible_labels':['car','motorcycle','bus','truck'],'repeat_policy':'every_ordered_pair',
        'aggregation_time':'entry','approaches':approaches,
        'routes':[{'from_approach':key,'to_approach':keys[(index+offset)%4],
                   'turn':{1:'left',2:'through',3:'right'}[offset]}
                  for index,key in enumerate(keys) for offset in [1,2,3]],
        'peak_periods':{'am':{'start':'07:00','end':'09:00'},'pm':{'start':'16:00','end':'19:00'}},
        'peak_step_minutes':15}

def box(x,y):return [x-.02,max(0.,y-.08),x+.02,y]

def run(points,cfg=None,*,times=None,confirmed_at=3,state=None,start_frame=1):
    compiled=prepare(cfg or config());events=[];snapshots=[]
    for index,(x,y) in enumerate(points,start_frame):
        at=T0+timedelta(seconds=times[index-start_frame] if times else (index-1)*.1)
        state,completed=advance(compiled,state,box=box(x,y),frame_id=index,timestamp=at,confirmed=index>=confirmed_at)
        events.extend(completed);snapshots.append(deepcopy(state))
    return state,events,snapshots

NORTH_SOUTH=[(.5,y) for y in [.1,.1,.3,.3,.5,.7,.9,.9]]

class TurningEngineTests(unittest.TestCase):
    def test_through_uses_entry_time_and_observed_evidence(self):
        _,events,_=run(NORTH_SOUTH)
        self.assertEqual(len(events),1)
        event=events[0]
        self.assertEqual((event['from_approach'],event['to_approach'],event['turn']),('north','south','through'))
        self.assertEqual(event['occurrence_index'],1)
        self.assertEqual(event['entered_at'],'2026-11-10T07:00:00.150000Z')
        self.assertEqual((event['entry_frame_before'],event['entry_frame_after']),(2,3))
        self.assertEqual((event['exit_frame_before'],event['exit_frame_after']),(6,7))

    def test_left_and_right_explicit_routes(self):
        for x,turn in [(.9,'left'),(.1,'right')]:
            with self.subTest(turn=turn):
                points=[(.5,.1),(.5,.1),(.5,.3),(.5,.3),(.5,.5),(x,.5),(x,.5)]
                _,events,_=run(points)
                self.assertEqual([e['turn'] for e in events],[turn])

    def test_actual_return_has_new_ordinal(self):
        points=NORTH_SOUTH+[(.5,y) for y in [.9,.7,.7,.5,.3,.1,.1]]
        _,events,_=run(points)
        self.assertEqual([e['occurrence_index'] for e in events],[1,2])
        self.assertEqual([e['from_approach'] for e in events],['north','south'])

    def test_track_born_inside_cannot_infer_entry(self):
        _,events,_=run([(.5,y) for y in [.5,.5,.9,.9]])
        self.assertEqual(events,[])

    def test_same_approach_uturn_not_forced_into_three_turn_classes(self):
        _,events,_=run([(.5,y) for y in [.1,.1,.3,.3,.1,.1]])
        self.assertEqual(events,[])

    def test_unconfirmed_geometry_waits_for_confirmation(self):
        _,events,_=run(NORTH_SOUTH,confirmed_at=99)
        self.assertEqual(events,[])
        state,_,_=run(NORTH_SOUTH,confirmed_at=99)
        _,events=advance(prepare(config()),state,box=box(.5,.9),frame_id=9,
                         timestamp=T0+timedelta(seconds=.8),confirmed=True)
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]['entry_frame_after'],3)

    def test_exit_confirmation_can_precede_entry_confirmation(self):
        cfg=config();cfg['approaches'][1].update(start=[.8,.15],end=[.8,.25])
        points=[(.5,.17),(.5,.17),(.5,.205),(.9,.205),(.9,.205),(.9,.24),(.9,.24)]
        _,events,snapshots=run(points,cfg)
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]['turn'],'left')
        self.assertLess(events[0]['entered_at'],events[0]['exited_at'])
        self.assertTrue(snapshots[4]['queue'])

    def test_observation_gap_resets_incomplete_traversal(self):
        _,events,_=run(NORTH_SOUTH,times=[0,.1,.2,.3,1.,1.1,1.2,1.3])
        self.assertEqual(events,[])

    def test_maximum_traversal_expires_with_continuous_observations(self):
        cfg=config();cfg['max_traversal_seconds']=1.
        points=NORTH_SOUTH[:4]+[(.5,.5)]*12+NORTH_SOUTH[-2:]
        _,events,_=run(points,cfg)
        self.assertEqual(events,[])

    def test_source_frame_replay_is_noop(self):
        state,_,_=run(NORTH_SOUTH)
        copy=deepcopy(state)
        after,events=advance(config(),state,box=box(.5,.1),frame_id=8,timestamp=T0,confirmed=True)
        self.assertEqual(after,copy);self.assertEqual(events,[])

    def test_missing_directed_route_does_not_guess(self):
        cfg=config();cfg['routes']=[row for row in cfg['routes'] if not(row['from_approach']=='north' and row['to_approach']=='south')]
        _,events,_=run(NORTH_SOUTH,cfg)
        self.assertEqual(events,[])

    def test_invalid_geometry_policy_and_peak_periods(self):
        for change in [lambda c:c.update(peak_step_minutes=True),lambda c:c['peak_periods']['am'].update(end='07:30'),
                       lambda c:c['approaches'][1].update(start=[.5,.1],end=[.5,.3]),
                       lambda c:c['routes'].append(deepcopy(c['routes'][0])),
                       lambda c:c.update(max_traversal_seconds=float('nan'))]:
            cfg=config();change(cfg)
            with self.assertRaises(ValueError):validate_config(cfg)

    def test_capture_config_copy_and_canonical_hash(self):
        cfg=config();validated=validate_config(cfg);digest=config_sha256(cfg)
        cfg['approaches'][0]['start'][0]=.1
        self.assertNotEqual(config_sha256(cfg),digest)
        self.assertEqual(validated['approaches'][0]['start'],[.35,.2])

if __name__=='__main__':unittest.main()
