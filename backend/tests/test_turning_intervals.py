from datetime import date, datetime, timedelta
import unittest

from traffic_api.turning_intervals import build_intervals, day_bounds

ROUTES = [{'from_approach':'north','to_approach':'south','turn':'through'},
          {'from_approach':'south','to_approach':'north','turn':'right'}]
PERIODS = {'am':{'start':'07:00','end':'09:00'},'pm':{'start':'16:00','end':'19:00'}}


def summary(events=(), coverage=(), step=15, day=date(2026, 11, 10), zone='Asia/Dubai', periods=PERIODS):
    return build_intervals(day, zone, ROUTES, events, coverage, peak_periods=periods, peak_step_minutes=step)


class TurningIntervalsTests(unittest.TestCase):
    def test_fold_window_cannot_cross_outside_wall_clock_peak_period_interior(self):
        periods={'am':{'start':'01:30','end':'02:30'},'pm':{'start':'16:00','end':'19:00'}}
        # 01:30EDT -> 01:30EST has valid-looking endpoints, but its middle
        # contains 01:00/01:15EST, outside the configured AM window.
        result=summary([(6,'north','south','through','car',10)],[(i,1) for i in range(6,10)],
            day=date(2026,11,1),zone='America/New_York',periods=periods)
        self.assertEqual(result['peaks']['am']['status'],'no_candidate')
        self.assertEqual(result['peaks']['site']['observed_count'],10)

    def test_calendar_half_open_boundaries_and_all_totals_reconcile_routes_labels(self):
        start, end = day_bounds(date(2026,11,10), 'Asia/Dubai')
        self.assertEqual(start.isoformat(), '2026-11-09T20:00:00+00:00')
        self.assertEqual((end-start).total_seconds(), 86400)
        result = summary([(0,'north','south','through','car',2), (95,'south','north','right','truck',3)], [(0,2)])
        for bins in (result['intervals_15m'], result['hourly'], [result['daily']]):
            self.assertEqual(sum(b['observed_count'] for b in bins), 5)
            for b in bins:
                self.assertEqual(b['observed_count'], sum(b['by_label'].values()))
                self.assertEqual(b['observed_count'], sum(r['observed_count'] for r in b['routes']))
                self.assertEqual([r['turn'] for r in b['routes']], ['through','right'])
        self.assertEqual(result['daily']['coverage'], 'partial')
        self.assertEqual(result['intervals_15m'][1]['coverage'], 'none')

    def test_missing_data_and_observed_zero_have_distinct_coverage(self):
        empty = summary()
        self.assertEqual(empty['daily']['coverage'], 'none')
        self.assertEqual(empty['peaks']['site']['status'], 'no_candidate')
        self.assertIsNone(empty['peaks']['site']['observed_count'])
        zero = summary(coverage=[(index,1) for index in range(28,32)])
        self.assertEqual(zero['peaks']['am']['observed_count'], 0)
        self.assertEqual(zero['peaks']['am']['coverage'], 'partial')
        self.assertEqual(zero['daily']['coverage'], 'partial')

    def test_rolling_and_fixed_steps_differ_with_all_four_observed_atoms_required(self):
        events = [(32,'north','south','through','car',10)]
        coverage = [(index,1) for index in range(28,33)]
        rolling = summary(events, coverage, 15)['peaks']['am']
        fixed = summary(events, coverage, 60)['peaks']['am']
        self.assertEqual(datetime.fromisoformat(rolling['window_start']).hour, 3)
        self.assertEqual(datetime.fromisoformat(rolling['window_start']).minute, 15)
        self.assertEqual(rolling['observed_count'], 10)
        self.assertEqual(fixed['observed_count'], 0)
        missing = summary(events, [(index,1) for index in (28,29,31,32)])
        self.assertEqual(missing['peaks']['am']['status'], 'no_candidate')

    def test_peak_ties_are_earliest_and_site_searches_outside_am_pm(self):
        result = summary([(0,'north','south','through','truck',9)], [(i,1) for i in range(96)])
        self.assertEqual(result['peaks']['am']['window_start'], result['intervals_15m'][28]['start'])
        self.assertEqual(result['peaks']['site']['window_start'], result['intervals_15m'][0]['start'])
        self.assertEqual(result['peaks']['site']['observed_count'], 9)
        self.assertEqual(result['peaks']['pm']['observed_count'], 0)

    def test_period_windows_must_fit_inside_bounds_and_short_period_has_no_candidate(self):
        periods = {'am':{'start':'07:15','end':'08:15'}, 'pm':{'start':'16:00','end':'16:30'}}
        result = summary(coverage=[(i,1) for i in range(96)], periods=periods)
        self.assertEqual(result['peaks']['am']['window_start'], result['intervals_15m'][29]['start'])
        self.assertEqual(result['peaks']['pm']['status'], 'no_candidate')

    def test_dst_days_reconcile_without_merging_repeated_hour_offsets(self):
        for day, atoms, hours in [(date(2026,3,8),92,23), (date(2026,11,1),100,25)]:
            result = summary(coverage=[(i,1) for i in range(atoms)], day=day, zone='America/New_York')
            self.assertEqual(len(result['intervals_15m']), atoms)
            self.assertEqual(len(result['hourly']), hours)
            self.assertEqual(result['daily']['analysed_frames'], atoms)
            self.assertEqual(sum(h['analysed_frames'] for h in result['hourly']), atoms)

    def test_peak_step_is_strict_and_required(self):
        for invalid in (True,False,30,15.0,'15'):
            with self.assertRaises(ValueError):
                summary(step=invalid)


if __name__ == '__main__':
    unittest.main()
