"""Observed-coordinate counter tests; never open media, a device or a DB."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import unittest

from traffic_api.passage_engine import (advance, config_sha256, quarter_start,
                                       validate_config, validate_context)

T0 = datetime(2026,11,9,19,59,59,900000,tzinfo=timezone.utc)


def config(**changes):
    return validate_config({'algorithm':'line_crossing_v1','anchor':'bottom_center',
        'start':[.2,.5],'end':[.8,.5],'deadband':.01,'stable_observations':2,
        'max_gap_seconds':.5,'timezone_name':'Asia/Dubai',
        'positive_label':'Side 1 to Side 2','negative_label':'Side 2 to Side 1',
        'eligible_labels':['car','motorcycle','bus','truck'],
        'repeat_policy':'every_stable_crossing', **changes})


def box(y, x=.5):
    return [x-.04,y-.1,x+.04,y]


class PassageEngineTests(unittest.TestCase):
    def run_points(self, points, *, cfg=None, confirmed_at=3, step=.05):
        state, events = None, []
        for i, point in enumerate(points,1):
            y, x = point if isinstance(point,tuple) else (point,.5)
            state, found = advance(cfg or config(),state,box=box(y,x),frame_id=i,
                timestamp=T0+timedelta(seconds=(i-1)*step),confirmed=i>=confirmed_at)
            events.extend(found)
        return state,events

    def test_every_stable_return_has_its_own_ordinal(self):
        state,events=self.run_points([.3,.3,.7,.7,.3,.3,.7,.7])
        self.assertEqual([e['crossing_index'] for e in events],[1,2,3])
        self.assertEqual([e['direction'] for e in events],
            ['negative_to_positive','positive_to_negative','negative_to_positive'])
        self.assertEqual(events[0]['frame_before'],2)
        self.assertEqual(events[0]['frame_after'],3)
        self.assertEqual(datetime.fromisoformat(events[0]['crossed_at'].replace('Z','+00:00')),
                         T0+timedelta(seconds=.075))
        self.assertEqual(state['pending'],[])

    def test_deadband_jitter_does_not_create_passages(self):
        points=[.3,.3]+[.495,.505]*20+[.51,.49]+[.3,.3]
        _,events=self.run_points(points)
        self.assertEqual(events,[])

    def test_touch_then_return_is_not_a_crossing(self):
        _,events=self.run_points([.3,.3,.5,.5,.3,.3])
        self.assertEqual(events,[])

    def test_touch_then_cross_uses_observed_contact_time(self):
        _,events=self.run_points([.3,.3,.5,.7,.7])
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]['crossed_at'],(T0+timedelta(seconds=.1)).isoformat().replace('+00:00','Z'))
        self.assertEqual((events[0]['frame_before'],events[0]['frame_after']),(3,4))

    def test_infinite_line_extension_does_not_count(self):
        _,events=self.run_points([(.3,.95),(.3,.95),(.7,.95),(.7,.95),
                                  (.7,.5),(.7,.5),(.3,.5),(.3,.5)])
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]['direction'],'positive_to_negative')

    def test_early_crossings_release_only_after_confirmation_at_original_times(self):
        state,events=self.run_points([.3,.3,.7,.7,.3,.3],confirmed_at=100)
        self.assertEqual(events,[])
        self.assertEqual(len(state['pending']),2)
        state,events=advance(config(),state,box=box(.3),frame_id=7,
            timestamp=T0+timedelta(seconds=.3),confirmed=True)
        self.assertEqual([e['crossing_index'] for e in events],[1,2])
        self.assertEqual(events[0]['frame_after'],3)
        self.assertEqual(state['pending'],[])

    def test_long_observation_gap_resets_continuity_without_inventing_a_crossing(self):
        state=None
        for i,y in enumerate([.3,.3],1):
            state,_=advance(config(),state,box=box(y),frame_id=i,
                timestamp=T0+timedelta(seconds=(i-1)*.05),confirmed=True)
        for i,y in enumerate([.7,.7,.3,.3],3):
            state,events=advance(config(),state,box=box(y),frame_id=i,
                timestamp=T0+timedelta(seconds=2+(i-3)*.05),confirmed=True)
            self.assertEqual(len(events),1 if i==6 else 0)
        self.assertEqual(events[0]['direction'],'positive_to_negative')

    def test_frame_id_gaps_are_not_observation_time_gaps(self):
        state=None;events=[]
        for i,(number,y) in enumerate(zip([1,100,200,400],[.3,.3,.7,.7])):
            state,found=advance(config(),state,box=box(y),frame_id=number,
                timestamp=T0+timedelta(seconds=i*.05),confirmed=True)
            events.extend(found)
        self.assertEqual(len(events),1)
        self.assertEqual((events[0]['frame_before'],events[0]['frame_after']),(100,200))

    def test_function_is_replay_deterministic_and_does_not_mutate_input(self):
        state,_=self.run_points([.3,.3,.7])
        original=deepcopy(state)
        arguments=dict(box=box(.7),frame_id=4,timestamp=T0+timedelta(seconds=.15),confirmed=True)
        self.assertEqual(advance(config(),state,**arguments),advance(config(),state,**arguments))
        self.assertEqual(state,original)
        with self.assertRaises(ValueError):
            advance(config(),state,box=box(.7),frame_id=3,timestamp=T0,confirmed=True)
        self.assertEqual(state,original)

    def test_reversing_directed_line_reverses_direction(self):
        _,events=self.run_points([.3,.3,.7,.7],cfg=config(start=[.8,.5],end=[.2,.5]))
        self.assertEqual(events[0]['direction'],'positive_to_negative')

    def test_snapshot_validation_rejects_mismatches_and_duplicate_ids(self):
        cfg=config();identity=str(uuid4())
        line={'id':identity,'config':cfg,'config_sha256':config_sha256(cfg)}
        self.assertEqual(validate_context({'version':1,'lines':[line]})['lines'][0]['id'],identity)
        for snapshot in ({'version':True,'lines':[]},{'version':1,'lines':[line,line]},
                         {'version':1,'lines':[{**line,'config_sha256':'0'*64}]},
                         {'version':1,'lines':[line]*9}):
            with self.subTest(snapshot=snapshot),self.assertRaises((ValueError,TypeError)):
                validate_context(snapshot)
        for change in ({'start':[.2,.5],'end':[.2,.5]},{'deadband':float('nan')},
                       {'stable_observations':True},{'max_gap_seconds':0},{'timezone_name':'../invalid'}):
            with self.subTest(change=change),self.assertRaises(ValueError):config(**change)

    def test_coverage_quarters_preserve_site_midnight_and_dst_fold(self):
        self.assertEqual(quarter_start(T0,'Asia/Dubai').isoformat(),'2026-11-09T19:45:00+00:00')
        first=datetime(2026,10,25,0,17,tzinfo=timezone.utc)
        second=datetime(2026,10,25,1,17,tzinfo=timezone.utc)
        self.assertEqual(quarter_start(first,'Europe/Skopje').isoformat(),'2026-10-25T00:15:00+00:00')
        self.assertEqual(quarter_start(second,'Europe/Skopje').isoformat(),'2026-10-25T01:15:00+00:00')


if __name__=='__main__':unittest.main()
