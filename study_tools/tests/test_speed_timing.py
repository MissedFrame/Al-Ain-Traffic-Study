"""Independent rational/UTC goldens over original real SpeedTracker evidence."""
import copy
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import unittest

from study_tools.speed_tracker import SpeedTracker
from study_tools.speed_timing import derive_observation_timing, verify_observation_timing

CAMERA = '11111111-1111-4111-8111-111111111111'
SESSION = '22222222-2222-4222-8222-222222222222'
EPOCH = 'synthetic-timing-epoch'
ORIGIN = '2026-11-14T08:00:00.000000Z'


def measurement(track=1, entry=Fraction(11), completion=Fraction(17), *, base=Fraction(1, 90000),
                gap=Fraction(1, 4), camera=CAMERA, session=SESSION, epoch=EPOCH, reverse=False):
    tracker = SpeedTracker({'id': 'synthetic-rational-section', 'version': 1, 'distance_m': 10,
        'gate_a': [[.1, .25], [.9, .25]], 'gate_b': [[.1, .75], [.9, .75]],
        'max_gap_s': 100, 'max_traversal_s': 100})
    points = (.875, .625, .375, .125) if reverse else (.125, .375, .625, .875)
    records = []
    for index, (instant, y) in enumerate(zip((entry-gap, entry+gap, completion-gap, completion+gap), points), 1):
        ticks = instant / base
        if ticks.denominator != 1:
            raise AssertionError('Fixture timestamp must be an exact native integer PTS')
        result = tracker.observe_frame(camera_id=camera, session_id=session, frame_id=index,
            source_time={'epoch': epoch, 'pts': int(ticks), 'time_base_num': base.numerator,
                         'time_base_den': base.denominator},
            boxes=[{'track_id': session + ':' + str(track), 'label': 'car',
                    'box': [.4, y-.1, .6, y], 'observed': True, 'confirmed': True}])
        records.extend(result['measurements'])
    if len(records) != 1:
        raise AssertionError('Real producer did not complete the fixture traversal')
    return records[0]


def anchor(*, pts=900000, num=1, den=90000, utc=ORIGIN, epoch=EPOCH, kind='test'):
    return {'schema_version': 1, 'epoch': epoch, 'anchor_pts': pts, 'time_base_num': num,
            'time_base_den': den, 'anchor_utc': utc, 'origin_kind': kind,
            'mapping_method': 'declared_offline_first_pts'}


def protocol_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
        ensure_ascii=True, allow_nan=False).encode('utf-8')).hexdigest()


class SpeedTimingTests(unittest.TestCase):
    def test_literal_nonzero_anchor_completion_and_original_identity_are_preserved(self):
        rows = [measurement(1, Fraction(11), Fraction(17)), measurement(2, Fraction(12), Fraction(16)),
                measurement(3, Fraction(13), Fraction(15))]
        for row, utc, speed in zip(rows, ['2026-11-14T08:00:07.000000Z',
            '2026-11-14T08:00:06.000000Z', '2026-11-14T08:00:05.000000Z'], [6, 9, 18]):
            with self.subTest(speed=speed):
                before, mapping = copy.deepcopy(row), anchor()
                result = derive_observation_timing(row, mapping)
                self.assertEqual(set(result), {'observed_at', 'observation_timing', 'observation_timing_sha256'})
                self.assertEqual(result['observed_at'], utc)
                self.assertEqual(row, before)
                self.assertEqual(mapping, anchor())
                self.assertEqual(row['speed_kmh'], speed)
                timing = result['observation_timing']
                self.assertEqual(set(timing), {'schema_version', 'measurement_id', 'payload_sha256', 'camera_id',
                    'session_id', 'source_epoch', 'observation_anchor', 'anchor_sha256', 'selected_instant',
                    'selected_source_seconds_rational', 'observed_at', 'precision'})
                self.assertEqual(timing['selected_instant'], 'section_traversal_completion')
                self.assertEqual(timing['selected_source_seconds_rational'], row['crossings'][1]['source_seconds_rational'])
                self.assertEqual(timing['precision'], 'utc_microsecond_half_even')
                self.assertEqual(timing['measurement_id'], row['measurement_id'])
                self.assertEqual(timing['payload_sha256'], row['payload_sha256'])
                self.assertEqual(timing['anchor_sha256'], protocol_hash(mapping))
                self.assertEqual(result['observation_timing_sha256'], protocol_hash(timing))
                self.assertEqual(verify_observation_timing(row, **result), result)

    def test_completion_precedes_later_confirmation_frame_and_uses_both_directions(self):
        for reverse in (False, True):
            row = measurement(reverse=reverse)
            result = derive_observation_timing(row, anchor())
            self.assertEqual(result['observed_at'], '2026-11-14T08:00:07.000000Z')
            self.assertEqual(row['crossings'][1]['after']['source_time']['pts'], 1552500)
            self.assertNotEqual(result['observation_timing']['selected_source_seconds_rational'], '69/4')

    def test_total_utc_microsecond_half_even_including_odd_anchor_not_offset_rounding(self):
        base = Fraction(1, 20000000)
        for offset, expected in [(Fraction(2, 5), '000000'), (Fraction(1, 2), '000000'),
                                 (Fraction(3, 5), '000001'), (Fraction(3, 2), '000002')]:
            with self.subTest(offset_microseconds=offset):
                delta = offset / 1000000
                row = measurement(entry=11+delta, completion=12+delta, base=base, gap=base)
                result = derive_observation_timing(row, anchor(pts=200000000, den=20000000,
                    utc='2026-11-14T07:59:58.000000Z'))
                self.assertEqual(result['observed_at'], '2026-11-14T08:00:00.' + expected + 'Z')
        row = measurement(entry=11+Fraction(1, 2000000), completion=12+Fraction(1, 2000000), base=base, gap=base)
        result = derive_observation_timing(row, anchor(pts=200000000, den=20000000,
            utc='2026-11-14T07:59:58.000001Z'))
        self.assertEqual(result['observed_at'], '2026-11-14T08:00:00.000002Z')

    def test_negative_and_huge_nonzero_pts_keep_small_exact_elapsed_mapping(self):
        for ticks in (-900000, 2**60):
            with self.subTest(anchor_pts=ticks):
                start = Fraction(ticks, 90000)
                row = measurement(entry=start+1, completion=start+3)
                result = derive_observation_timing(row, anchor(pts=ticks))
                self.assertEqual(result['observed_at'], '2026-11-14T08:00:03.000000Z')

    def test_aware_equivalent_projection_and_local_midnight_straddle(self):
        row = measurement()
        result = derive_observation_timing(row, anchor())
        for projection in ('2026-11-14T12:00:07+04:00', datetime(2026, 11, 14, 8, 0, 7, tzinfo=timezone.utc)):
            self.assertEqual(verify_observation_timing(row, projection, result['observation_timing'],
                result['observation_timing_sha256']), result)
        row = measurement(entry=Fraction(25, 2), completion=Fraction(61, 3), base=Fraction(1, 90000))
        result = derive_observation_timing(row, anchor(utc='2026-11-14T19:59:50.000000Z'))
        self.assertEqual(result['observed_at'], '2026-11-14T20:00:00.333333Z')
        self.assertEqual(result['observation_timing']['selected_source_seconds_rational'], '61/3')

    def test_absence_is_all_null_unknown_but_partial_state_is_rejected(self):
        row = measurement()
        self.assertIsNone(derive_observation_timing(row, None))
        self.assertIsNone(verify_observation_timing(row, None, None, None))
        result = derive_observation_timing(row, anchor())
        values = [result['observed_at'], result['observation_timing'], result['observation_timing_sha256']]
        for missing in range(3):
            broken = values.copy()
            broken[missing] = None
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                verify_observation_timing(row, *broken)

    def test_invalid_anchor_epoch_base_origin_schema_and_precision_fail_without_mutation(self):
        row = measurement()
        for change in ({'epoch': 'new-unmapped-epoch'}, {'time_base_den': 45000}, {'anchor_pts': True},
                       {'schema_version': True}, {'schema_version': 2}, {'origin_kind': 'decode'},
                       {'mapping_method': 'created_at'}, {'anchor_utc': '2026-11-14T08:00:00'},
                       {'anchor_utc': '2026-11-14T08:00:00.0000001Z'}, {'anchor_pts': 2**63},
                       {'anchor_utc': '9999-12-31T23:59:59.999999Z'}, {'extra': True}):
            mapping = {**anchor(), **change}
            before = copy.deepcopy(mapping)
            with self.subTest(change=change), self.assertRaises(ValueError):
                derive_observation_timing(row, mapping)
            self.assertEqual(mapping, before)

    def test_hash_projection_and_nested_binding_tampering_are_rejected(self):
        row = measurement()
        result = derive_observation_timing(row, anchor())
        with self.assertRaises(ValueError):
            verify_observation_timing(row, '2026-11-14T08:00:08.000000Z', result['observation_timing'], result['observation_timing_sha256'])
        with self.assertRaises(ValueError):
            verify_observation_timing(row, result['observed_at'], result['observation_timing'], '0'*64)
        for field, value in [('measurement_id', '0'*64), ('payload_sha256', '0'*64),
                             ('selected_instant', 'entry'), ('precision', 'float_seconds'), ('schema_version', True)]:
            timing = {**result['observation_timing'], field: value}
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_observation_timing(row, result['observed_at'], timing, protocol_hash(timing))
        with self.assertRaises(ValueError):
            verify_observation_timing(row, datetime(2026, 11, 14, 8, 0, 7), result['observation_timing'], result['observation_timing_sha256'])


if __name__ == '__main__':
    unittest.main()
