"""Independent passage edge cases; no media, service or database connection."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock
from uuid import UUID

from traffic_api.passage_engine import (advance, config_sha256, context_sha256,
                                       validate_config, validate_context)
from traffic_api.passage_store import apply_frame


T0 = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
LINE_A = '00000000-0000-4000-8000-000000000001'
LINE_B = '00000000-0000-4000-8000-000000000002'
CAMERA = '00000000-0000-4000-8000-000000000003'
SESSION = '00000000-0000-4000-8000-000000000004'


def configuration(**changes):
    return validate_config({
        'algorithm': 'line_crossing_v1', 'anchor': 'bottom_center',
        'start': [.2, .5], 'end': [.8, .5], 'deadband': .01,
        'stable_observations': 2, 'max_gap_seconds': .5,
        'timezone_name': 'Asia/Dubai', 'positive_label': 'Side 1 to Side 2',
        'negative_label': 'Side 2 to Side 1',
        'eligible_labels': ['car', 'motorcycle', 'bus', 'truck'],
        'repeat_policy': 'every_stable_crossing', **changes,
    })


def snapshot(identity=LINE_A, **changes):
    config = configuration(**changes)
    return {'id': identity, 'config': config, 'config_sha256': config_sha256(config)}


def context(*lines):
    return validate_context({'version': 1, 'lines': list(lines)})


def observed_box(x, bottom, top=None):
    return [x - .04, bottom - .1 if top is None else top, x + .04, bottom]


def walk(points, *, config=None, confirmed=True):
    state, events = None, []
    for number, (x, bottom, seconds) in enumerate(points, 1):
        state, found = advance(config or configuration(), state, box=observed_box(x, bottom),
                               frame_id=number, timestamp=T0 + timedelta(seconds=seconds),
                               confirmed=confirmed)
        events.extend(found)
    return state, events


class PassageBoundaryTests(unittest.TestCase):
    def test_outside_contact_does_not_count_the_shortcut_chord_through_the_line(self):
        # The first-to-last chord intersects the line, but the actual observed
        # path contacts its infinite extension outside the endpoint instead.
        _, events = walk([(.5, .3, 0), (.5, .3, .05), (.95, .5, .1),
                          (.5, .7, .15), (.5, .7, .2)])
        self.assertEqual(events, [])

    def test_endpoint_contact_counts_actual_path_even_when_shortcut_chord_misses(self):
        _, events = walk([(.95, .3, 0), (.95, .3, .05), (.8, .5, .1),
                          (.95, .7, .15), (.95, .7, .2)])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['direction'], 'negative_to_positive')
        self.assertEqual((events[0]['frame_before'], events[0]['frame_after']), (3, 4))
        self.assertEqual(events[0]['crossed_at'], (T0 + timedelta(seconds=.1)).isoformat().replace('+00:00', 'Z'))

    def test_endpoint_is_inclusive_but_a_path_just_outside_is_excluded(self):
        for x, expected_count in ((.2, 1), (.19999, 0), (.8, 1), (.80001, 0)):
            with self.subTest(x=x):
                _, events = walk([(x, .3, 0), (x, .3, .05), (x, .7, .1), (x, .7, .15)])
                self.assertEqual(len(events), expected_count)

    def test_maximum_observation_gap_is_inclusive_and_larger_gap_breaks_the_crossing(self):
        for crossing_time, expected_count in ((.6, 1), (.600001, 0)):
            with self.subTest(crossing_time=crossing_time):
                _, events = walk([(.5, .3, 0), (.5, .3, .1),
                                  (.5, .7, crossing_time), (.5, .7, crossing_time + .05)])
                self.assertEqual(len(events), expected_count)
                if events:
                    self.assertEqual(events[0]['crossed_at'],
                                     (T0 + timedelta(seconds=.35)).isoformat().replace('+00:00', 'Z'))

    def test_box_centre_crossing_without_bottom_anchor_crossing_does_not_count(self):
        state, events = None, []
        for number, top in enumerate((.55, .55, .1, .1), 1):
            state, found = advance(configuration(), state, box=observed_box(.5, .6, top),
                                   frame_id=number, timestamp=T0 + timedelta(seconds=number * .05),
                                   confirmed=True)
            events.extend(found)
        self.assertEqual(events, [])

    def test_clock_rollback_discards_future_tentative_evidence_without_reusing_ordinal(self):
        state, events = walk([(.5, .3, 0), (.5, .3, .1), (.5, .7, .2), (.5, .7, .3)],
                             confirmed=False)
        self.assertEqual(events, [])
        self.assertEqual(len(state['pending']), 1)
        original = deepcopy(state)
        state, events = advance(configuration(), state, box=observed_box(.5, .7), frame_id=5,
                                timestamp=T0 + timedelta(seconds=.05), confirmed=True)
        self.assertEqual(events, [])
        self.assertEqual(original['pending'][0]['crossing_index'], 1)
        for number, bottom, seconds in ((6, .7, .15), (7, .3, .25), (8, .3, .35)):
            state, events = advance(configuration(), state, box=observed_box(.5, bottom),
                                    frame_id=number, timestamp=T0 + timedelta(seconds=seconds), confirmed=True)
        self.assertEqual([event['crossing_index'] for event in events], [2])
        self.assertEqual(events[0]['direction'], 'positive_to_negative')

    def test_json_restart_preserves_crossing_evidence_and_retry_does_not_consume_state(self):
        state, events = walk([(.5, .3, 0), (.5, .3, .1), (.5, .7, .2)], confirmed=False)
        self.assertEqual(events, [])
        restored = json.loads(json.dumps(state))
        arguments = dict(box=observed_box(.5, .7), frame_id=4,
                         timestamp=T0 + timedelta(seconds=.3), confirmed=True)
        first = advance(configuration(), restored, **arguments)
        second = advance(configuration(), restored, **arguments)
        self.assertEqual(first, second)
        self.assertEqual(restored, state)
        self.assertEqual(len(first[1]), 1)
        self.assertEqual(first[1][0]['crossing_index'], 1)
        self.assertEqual((first[1][0]['frame_before'], first[1][0]['frame_after']), (2, 3))
        self.assertEqual(first[1][0]['crossed_at'],
                         (T0 + timedelta(seconds=.15)).isoformat().replace('+00:00', 'Z'))

    def test_separate_source_state_cannot_bridge_a_fragmented_track_crossing(self):
        before, _ = walk([(.5, .3, 0), (.5, .3, .05)])
        after, events = walk([(.5, .7, .1), (.5, .7, .15)])
        self.assertEqual(events, [])
        self.assertEqual(before['ordinal'], 0)
        self.assertEqual(after['ordinal'], 0)

    def test_snapshot_order_is_canonical_and_changed_config_cannot_reuse_digest(self):
        first, second = snapshot(LINE_A), snapshot(LINE_B, timezone_name='UTC')
        self.assertEqual(context_sha256(context(first, second)), context_sha256(context(second, first)))
        forged = deepcopy(first)
        forged['config']['end'] = [.7, .5]
        with self.assertRaisesRegex(ValueError, 'digest'):
            validate_context({'version': 1, 'lines': [forged]})
        self.assertEqual(first['config']['end'], [.8, .5])

    def test_invalid_observation_does_not_mutate_buffered_unconfirmed_crossings(self):
        state, _ = walk([(.5, .3, 0), (.5, .3, .05), (.5, .7, .1), (.5, .7, .15)],
                        confirmed=False)
        original = deepcopy(state)
        for arguments in ({'frame_id': 4}, {'timestamp': T0.replace(tzinfo=None)},
                          {'confirmed': 1}, {'box': [.5, .4, .5, .7]}):
            base = dict(box=observed_box(.5, .7), frame_id=5,
                        timestamp=T0 + timedelta(seconds=.2), confirmed=True)
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                advance(configuration(), state, **{**base, **arguments})
            self.assertEqual(state, original)


class PassageStoreBoundaryTests(unittest.TestCase):
    def test_legacy_frame_does_not_read_or_write_counting_or_coverage(self):
        database = MagicMock()
        apply_frame(database, {'frame_id': 999, 'objects': []})
        self.assertEqual(database.mock_calls, [])

    def test_empty_pinned_context_does_not_establish_line_coverage(self):
        empty = context()
        database = MagicMock()
        database.get.return_value = SimpleNamespace(context=empty, context_sha256=context_sha256(empty))
        apply_frame(database, {'counting_context': empty, 'session_id': SESSION, 'camera_id': CAMERA})
        database.execute.assert_not_called()
        database.scalars.assert_not_called()
        database.add.assert_not_called()

    def test_an_existing_session_rejects_a_different_valid_revision_before_writes(self):
        original = context(snapshot())
        changed = context(snapshot(LINE_B, start=[.2, .6], end=[.8, .6]))
        database = MagicMock()
        database.get.return_value = SimpleNamespace(context=original, context_sha256=context_sha256(original))
        with self.assertRaisesRegex(ValueError, 'changed within'):
            apply_frame(database, {'counting_context': changed, 'session_id': SESSION, 'camera_id': CAMERA})
        database.execute.assert_not_called()
        database.scalars.assert_not_called()
        database.add.assert_not_called()
        database.flush.assert_not_called()

    def test_confirmation_cannot_emit_passages_without_its_vehicle_track(self):
        pending, _ = walk([(.5, .3, 0), (.5, .3, .05), (.5, .7, .1), (.5, .7, .15)],
                          confirmed=False)
        bound = context(snapshot())
        database = MagicMock()
        database.get.return_value = SimpleNamespace(context=bound, context_sha256=context_sha256(bound))
        existing = SimpleNamespace(line_id=UUID(LINE_A), source_track_id=7, state=pending)
        database.scalars.side_effect = [SimpleNamespace(all=lambda: [existing]),
                                        SimpleNamespace(all=lambda: [])]
        event = {'counting_context': bound, 'session_id': SESSION, 'camera_id': CAMERA,
                 'frame_id': 5, 'timestamp': T0 + timedelta(seconds=.2),
                 'tracking': {'algorithm': 'motion_v2', 'ended_ids': []},
                 'objects': [{'label': 'car', 'track_id': 7, 'box': observed_box(.5, .7), 'confirmed': True}]}
        with self.assertRaisesRegex(ValueError, 'committed vehicle track'):
            apply_frame(database, event)
        # SQL transaction behavior belongs to the separate real-PostgreSQL
        # store suite; this boundary test establishes the missing-row rejection.
        self.assertEqual(pending['pending'][0]['crossing_index'], 1)


if __name__ == '__main__':
    unittest.main()
