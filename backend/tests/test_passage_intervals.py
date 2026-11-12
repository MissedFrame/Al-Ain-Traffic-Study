from datetime import date, datetime, timedelta
import unittest

from traffic_api.passage_intervals import build_intervals, day_bounds


class PassageIntervalTests(unittest.TestCase):
    def test_empty_day_is_unobserved_not_verified_zero(self):
        result = build_intervals(date(2026, 11, 9), 'Asia/Dubai')
        self.assertEqual(len(result['intervals_15m']), 96)
        self.assertEqual(len(result['hourly']), 24)
        self.assertEqual(result['daily']['observed_count'], 0)
        self.assertTrue(all(row['coverage'] == 'none' for row in result['intervals_15m']))
        self.assertEqual(result['daily']['local_start'], '2026-11-09T00:00:00+04:00')

    def test_every_summary_uses_same_events_directions_labels_and_coverage(self):
        result = build_intervals(date(2026, 11, 9), 'Asia/Dubai',
            [(0, 'negative_to_positive', 'car', 2), (3, 'positive_to_negative', 'truck', 1),
             (4, 'negative_to_positive', 'motorcycle', 3), (95, 'positive_to_negative', 'bus', 4)],
            [(0, 100), (0, 20), (4, 50)])
        for rows in (result['intervals_15m'], result['hourly'], [result['daily']]):
            self.assertEqual(sum(row['observed_count'] for row in rows), 10)
            self.assertEqual(sum(row['analysed_frames'] for row in rows), 170)
            self.assertEqual(sum(row['directions']['negative_to_positive'] for row in rows), 5)
            self.assertEqual(sum(row['by_label']['truck'] for row in rows), 1)
        self.assertEqual(result['intervals_15m'][0]['coverage'], 'partial')
        self.assertEqual(result['intervals_15m'][1]['coverage'], 'none')
        self.assertEqual(result['daily']['coverage'], 'partial')

    def test_spring_forward_uses_successive_local_midnights(self):
        day = date(2026, 3, 8)
        start, end = day_bounds(day, 'America/New_York')
        self.assertEqual(end - start, timedelta(hours=23))
        result = build_intervals(day, 'America/New_York')
        self.assertEqual(len(result['intervals_15m']), 92)
        self.assertEqual(len(result['hourly']), 23)
        self.assertFalse(any('T02:' in row['local_start'] for row in result['hourly']))

    def test_fall_back_repeated_hours_remain_distinct(self):
        result = build_intervals(date(2026, 11, 1), 'America/New_York',
            [(4, 'negative_to_positive', 'car', 1), (8, 'positive_to_negative', 'car', 2)])
        repeated = [row for row in result['hourly'] if 'T01:' in row['local_start']]
        self.assertEqual(len(result['intervals_15m']), 100)
        self.assertEqual(len(result['hourly']), 25)
        self.assertEqual([row['observed_count'] for row in repeated], [1, 2])
        self.assertEqual([row['local_start'][-6:] for row in repeated], ['-04:00', '-05:00'])

    def test_lord_howe_half_hour_fold_is_not_merged(self):
        result = build_intervals(date(2026, 4, 5), 'Australia/Lord_Howe')
        self.assertEqual(len(result['intervals_15m']), 98)
        repeated = [row for row in result['hourly'] if 'T01:' in row['local_start']]
        self.assertEqual(len(repeated), 2)
        durations = [datetime.fromisoformat(row['end']) - datetime.fromisoformat(row['start']) for row in repeated]
        self.assertEqual(durations, [timedelta(hours=1), timedelta(minutes=30)])

    def test_lord_howe_half_hour_spring_coverage_uses_short_hour(self):
        result = build_intervals(date(2026, 10, 4), 'Australia/Lord_Howe')
        self.assertEqual(len(result['intervals_15m']), 94)
        short = next(row for row in result['hourly'] if 'T02:30:' in row['local_start'])
        self.assertEqual(datetime.fromisoformat(short['end']) - datetime.fromisoformat(short['start']), timedelta(minutes=30))

    def test_late_events_revise_the_original_provisional_bucket(self):
        first = build_intervals(date(2026, 11, 9), 'Asia/Dubai', coverage_atoms=[(0, 1)])
        later = build_intervals(date(2026, 11, 9), 'Asia/Dubai', [(0, 'negative_to_positive', 'car', 1)], [(0, 1)])
        self.assertEqual(first['daily']['observed_count'], 0)
        self.assertEqual(later['daily']['observed_count'], 1)
        self.assertEqual(later['intervals_15m'][0]['observed_count'], 1)
        self.assertEqual(first['daily']['coverage'], later['daily']['coverage'])


if __name__ == '__main__':
    unittest.main()
