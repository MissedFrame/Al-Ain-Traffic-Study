"""Property checks for counting. No cameras, services or data files required."""
from datetime import datetime, timedelta, timezone
from itertools import product
import json
import random
import unittest

from traffic_api import passage_engine as passages
from traffic_api import turning_engine as turns
from test_passage_engine import config, box
from test_turning_engine import config as junction, box as turn_box


BASE = datetime(2026, 12, 31, 19, 59, 59, 850000, tzinfo=timezone.utc)
DIRECTIONS = ('negative_to_positive', 'positive_to_negative')


def cross(points, cfg, step=40000, confirm=1, checkpoint=None):
    state, events = None, []
    for idx, (x, y) in enumerate(points, 1):
        kwargs = dict(box=box(y, x), frame_id=idx * 7, confirmed=idx >= confirm,
                      timestamp=BASE + timedelta(microseconds=step*(idx-1)))
        if checkpoint == idx:
            state = json.loads(json.dumps(state, allow_nan=False))
        state, new = passages.advance(cfg, state, **kwargs)
        events.extend(new)
    return events


class CountingEdgeTests(unittest.TestCase):
    def test_all_short_side_sequences_against_independent_streak_counter(self):
        # No contacts, no gaps. A stable side is established on two
        # consecutive observations. A single excursion can never count.
        cfg = config()
        for seq in product((0, 1), repeat=10):
            stable, expected = None, []
            for prior, value in zip(seq, seq[1:]):
                if prior == value:
                    if stable is not None and stable != value:
                        expected.append(DIRECTIONS[1-value])
                    stable = value
            result = cross([(.5, .3+.4*side) for side in seq], cfg)
            self.assertEqual([e['direction'] for e in result], expected, seq)
            self.assertEqual([e['crossing_index'] for e in result], list(range(1,len(expected)+1)), seq)

    def test_finite_gate_endpoint_and_gap_matrix(self):
        for x, step, reverse in product((.19999,.2,.20001,.5,.79999,.8,.80001),
                                        (1, 499999, 500000, 500001, 1000000), (False, True)):
            points = [(x,y) for y in (.3,.3,.7,.7)]
            if reverse:
                points.reverse()
            result = cross(points, config(), step)
            self.assertEqual(len(result), int(.2 <= x <= .8 and step <= 500000), (x,step,reverse))
            if result:
                self.assertEqual(result[0]['direction'], DIRECTIONS[reverse])

    def test_seeded_line_reversal_and_restart_invariance(self):
        rng = random.Random(271828)
        cfg = config()
        reversed_line = config(start=cfg['end'], end=cfg['start'])
        for _ in range(200):
            x = rng.uniform(.15,.85)
            points = [(x,rng.choice([.2,.42,.499,.5,.501,.6,.75])) for _ in range(16)]
            count = rng.randint(1,16)
            reference = cross(points, cfg, confirm=count)
            self.assertEqual(reference, cross(points, cfg, confirm=count, checkpoint=rng.randint(1,16)))
            backwards = cross(points, reversed_line, confirm=count)
            flipped = [dict(e, direction=DIRECTIONS[1-DIRECTIONS.index(e['direction'])]) for e in reference]
            self.assertEqual(flipped, backwards, points)

    def test_quarter_boundary_examples_and_fall_back_fold(self):
        check = passages.quarter_start
        for offset in (-1, 0, 1, 899999999, 900000000):
            moment = datetime(2027,1,1,tzinfo=timezone.utc) + timedelta(microseconds=offset)
            for zone in ('UTC','Asia/Dubai','Asia/Kathmandu','Australia/Adelaide'):
                quarter = check(moment, zone)
                self.assertTrue(quarter <= moment < quarter+timedelta(minutes=15))
                self.assertEqual(check(quarter, zone), quarter)
        first = datetime(2026,11,1,5,31,tzinfo=timezone.utc)
        second = first+timedelta(hours=1)
        self.assertEqual(check(second,'America/New_York')-check(first,'America/New_York'), timedelta(hours=1))

    def test_delayed_confirmation_does_not_move_year_end_event(self):
        points = [(.5,y) for y in [.3,.3,.7,.7,.3,.3,.7,.7,.3,.3]]
        immediate = cross(points, config(), step=100000)
        self.assertEqual(len(immediate),4)
        self.assertEqual(immediate[0]['crossed_at'], '2026-12-31T20:00:00Z')
        for n in range(1,11):
            self.assertEqual(cross(points, config(), step=100000, confirm=n, checkpoint=n), immediate)

    def test_all_directed_junction_movements_and_confirmation_timing(self):
        outside = {'north':(.5,.1),'east':(.9,.5),'south':(.5,.9),'west':(.1,.5)}
        cfg = junction()
        compiled = turns.prepare(cfg)
        for source, target, confirm, gap in product(outside, outside, (1,3,7,9), (100000,500000,500001)):
            route = next((r for r in cfg['routes'] if r['from_approach']==source
                          and r['to_approach']==target), None)
            points = [outside[source]]*2 + [(.5,.5)]*4 + [outside[target]]*3
            state, events = None, []
            for n, (x,y) in enumerate(points, 1):
                stamp = BASE+timedelta(microseconds=n*100000 + (gap-100000 if n>=5 else 0))
                state, new = turns.advance(compiled, state, box=turn_box(x,y), frame_id=n,
                                           timestamp=stamp, confirmed=n >= confirm)
                self.assertFalse(new and n < confirm)
                state = json.loads(json.dumps(state, allow_nan=False))
                events.extend(new)
            expected = [route['turn']] if route and gap<=500000 else []
            self.assertEqual([e['turn'] for e in events], expected, (source,target,confirm,gap))
            for e in events:
                self.assertEqual((e['from_approach'], e['to_approach']), (source, target))
                self.assertLess(e['entered_at'], e['exited_at'])
