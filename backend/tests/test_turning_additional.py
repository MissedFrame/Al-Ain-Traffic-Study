"""Independent boundary examples for ordered observed approach crossings."""
from datetime import timedelta
import unittest

from traffic_api.turning_engine import advance, prepare
from test_turning_engine import T0, box, config


def observe(points, *, cfg=None, times=None):
    compiled = prepare(cfg or config())
    state = None
    events = []
    for index, (x, y) in enumerate(points):
        state, completed = advance(
            compiled, state, box=box(x, y), frame_id=index + 1,
            timestamp=T0 + timedelta(seconds=times[index] if times else index * .1),
            confirmed=True,
        )
        events.extend(completed)
    return events


class TurningAdditionalTests(unittest.TestCase):
    def test_two_gates_crossed_in_one_observation_keep_interpolated_order(self):
        # Both edges have identical frame evidence but different occurrence times.
        events = observe([(.5, .1), (.5, .1), (.5, .9), (.5, .9)])
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual((event['from_approach'], event['to_approach']), ('north', 'south'))
        self.assertEqual(event['entered_at'], '2026-11-10T07:00:00.112500Z')
        self.assertEqual(event['exited_at'], '2026-11-10T07:00:00.187500Z')
        self.assertEqual((event['entry_frame_before'], event['entry_frame_after']), (2, 3))
        self.assertEqual((event['exit_frame_before'], event['exit_frame_after']), (2, 3))

    def test_clock_rollback_discards_incomplete_entry(self):
        points = [(.5, y) for y in [.1, .1, .3, .3, .5, .7, .9, .9]]
        events = observe(points, times=[0, .1, .2, .3, .2, .3, .4, .5])
        self.assertEqual(events, [])

    def test_two_entries_without_exit_cannot_select_a_route(self):
        cfg = config()
        cfg['approaches'][1]['enter_direction'] = 'positive_to_negative'
        # North entry, east entry, then south exit: choosing either entry is a guess.
        points = [(.5, .1), (.5, .1), (.5, .3), (.5, .3),
                  (.9, .5), (.9, .5), (.5, .7), (.5, .7), (.5, .9), (.5, .9)]
        self.assertEqual(observe(points, cfg=cfg), [])

    def test_exit_before_traversal_deadline_survives_late_stability_confirmation(self):
        cfg = config()
        cfg['max_traversal_seconds'] = 1.
        points = [(.5, y) for y in [.1, .1, .3, .3, .5, .7, .9, .9]]
        # Entry .15s, exit 1.10s: .95s traversal is valid. Stability confirms
        # at 1.30s, after the 1.15s deadline; confirmation time is not exit time.
        events = observe(points, cfg=cfg, times=[0, .1, .2, .3, .5, 1., 1.2, 1.3])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['entered_at'], '2026-11-10T07:00:00.150000Z')
        self.assertEqual(events[0]['exited_at'], '2026-11-10T07:00:01.100000Z')


if __name__ == '__main__':
    unittest.main()
