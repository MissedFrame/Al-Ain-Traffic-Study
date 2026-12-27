"""Observed-coordinate counter tests; never open media, a device or a DB."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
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

    def test_field_rearm_ignores_wobble_but_keeps_a_real_return(self):
        cfg = config(repeat_policy='clear_before_return')
        # Each wobble lasts long enough to satisfy the legacy two-frame rule.
        points = [.4, .4] + [.52, .52, .48, .48] * 3
        state, events = self.run_points(points, cfg=cfg)
        self.assertEqual(len(self.run_points(points)[1]), 6)
        self.assertEqual([e['crossing_index'] for e in events], [1])
        self.assertTrue(state['await_clear'])
        # Serialize between segments. A single outlier must not rearm the line.
        state = json.loads(json.dumps(state))
        for fid, y in enumerate([.60, .45, .45, .56, .56, .43, .43], len(points)+1):
            state, new = advance(cfg, state, box=box(y), frame_id=fid,
                                 timestamp=T0+timedelta(seconds=(fid-1)*.05), confirmed=True)
            events.extend(new)
        self.assertEqual([(e['crossing_index'], e['direction'], e['frame_before']) for e in events],
                         [(1,'negative_to_positive',2), (2,'positive_to_negative',19)])

    def test_field_rearm_scales_to_vehicle_width_on_vertical_line(self):
        cfg = config(start=[.5,.1], end=[.5,.9], repeat_policy='clear_before_return')
        points = [(.5, x) for x in [.4, .4, .522, .522, .47, .47]]
        self.assertEqual(len(self.run_points(points, cfg=cfg)[1]), 1)
        points[2:4] = [(.5, .53)] * 2
        self.assertEqual(len(self.run_points(points, cfg=cfg)[1]), 2)

    def test_field_gap_with_reverse_lateral_jump_starts_a_fresh_side(self):
        def count_after_gap(leading, x, skipped):
            cfg = config(repeat_policy='clear_before_return')
            state, events = self.run_points(leading, cfg=cfg)
            for i, y in enumerate([.45, .44, .55, .56], len(leading)+skipped+1):
                state, observed = advance(cfg, state, box=box(y, x), frame_id=i,
                                          timestamp=T0+timedelta(seconds=(i-1)*.05), confirmed=True)
                events.extend(observed)
            return [e['direction'] for e in events]

        both = ['positive_to_negative', 'negative_to_positive']
        away = [.52, .54, .56]
        self.assertEqual(count_after_gap(away, .55, 3), both[1:])
        self.assertEqual(count_after_gap(away, .55, 0), both)
        self.assertEqual(count_after_gap(away, .5, 3), both)
        self.assertEqual(count_after_gap(list(reversed(away)), .55, 3), both)

    def test_field_rearm_resets_at_gap_and_retains_pending_crossing(self):
        cfg = config(repeat_policy='clear_before_return')
        state, events = self.run_points([.4,.4,.52,.52,.48,.48], cfg=cfg, confirmed_at=100)
        self.assertFalse(events)
        for fid, y in enumerate([.6,.6,.4,.4], 7):
            state, new = advance(cfg, state, box=box(y), frame_id=fid,
                                 timestamp=T0+timedelta(seconds=1+fid*.05), confirmed=True)
            events.extend(new)
        self.assertEqual([e['frame_before'] for e in events], [2,8])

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
