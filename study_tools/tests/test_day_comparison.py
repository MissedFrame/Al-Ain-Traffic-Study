"""Independent synthetic reporting goldens; never representative field observations."""
import copy
import csv
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from study_tools.contracts import canonical, digest, new_study, validate_study
from study_tools.acceptance import evaluate_study
from study_tools.reporting import build_package
from study_tools.spool import SpoolWriter, BASE_RAW_COLUMNS
from study_tools.speed_reports import SPEED_RAW_COLUMNS, SPEED_SUMMARY_COLUMNS, SPEED_GROUP_COLUMNS
from study_tools.day_comparison import ComparisonAccumulator, compare_means


def policy(**changes):
    value = {'schema_version': 1, 'weekday_iso_days': [1, 2, 3, 4, 5],
             'weekend_iso_days': [6, 7], 'excluded_local_dates': []}
    value.update(changes)
    return value


def study(*, configured=True, zone='Asia/Dubai'):
    value = new_study('Synthetic comparison ONLY', 'No field evidence', zone, str(UUID(int=9100)))
    value.update(data_kind='synthetic', readiness_request=None)
    value['source_selection'] = {'camera_ids': [str(UUID(int=9101))],
        'start': '2026-11-08T20:00:00Z', 'end': '2026-11-16T20:00:00Z'}
    if configured:
        value.update(schema_version=2, day_comparison=policy())
    return value


def events(groups=None):
    # Independent literal daily populations, not generated from comparison answers.
    groups = groups if groups is not None else [
        ('2026-11-09T08:00:00Z', 2, {}), ('2026-11-11T08:00:00Z', 4, {}),
        ('2026-11-14T08:00:00Z', 1, {}), ('2026-11-15T08:00:00Z', 3, {})]
    result = []
    for stamp, count, changes in groups:
        for _ in range(count):
            index = len(result) + 1
            row = dict.fromkeys(BASE_RAW_COLUMNS['events'])
            row.update(id=str(UUID(int=9200 + index)), occurred_at=stamp,
                session_id=str(UUID(int=9102)), camera_id=str(UUID(int=9101)),
                track_id=str(UUID(int=9300 + index)), source_track_id=index,
                line_id=str(UUID(int=9103)), line_version=1, line_config_sha256='b' * 64,
                context_sha256='a' * 64, direction='negative_to_positive',
                observed_label='car', study_class=None)
            row.update(changes)
            result.append(row)
    return result


def snapshot(root, document, rows, *, version=2):
    writer = SpoolWriter(root, document)
    try:
        for name, columns in BASE_RAW_COLUMNS.items():
            writer.write(name, columns, sorted(rows, key=lambda row: row['id']) if name == 'events' else [], ['id'])
        if version == 3:
            writer.write('speed_measurements', SPEED_RAW_COLUMNS, [], ['id'])
            writer.write('speed_summary', SPEED_SUMMARY_COLUMNS, [], SPEED_GROUP_COLUMNS)
        descriptor = writer.publish({'authoritative': True, 'synthetic': True,
            'scope': 'Generated contract fixture, not PostgreSQL/field observations'}, [])
    finally:
        writer.abort()
    return descriptor


def csv_table(package, manifest, name):
    table = next(item for item in manifest['tables'] if item['name'] == name)
    result = []
    for part in table['parts']:
        with (package / part['name']).open(encoding='utf-8-sig', newline='') as stream:
            result.extend(csv.DictReader(stream))
    return result


def historical_snapshot(root, document, rows, version):
    """Literal pre-feature snapshot2/3 inventory, independent of current writer."""
    columns = {
        'events': ['id', 'occurred_at', 'session_id', 'camera_id', 'track_id', 'line_id', 'source_track_id',
                   'direction', 'line_version', 'line_config_sha256', 'observed_label', 'route', 'study_class',
                   'reference_id', 'context_sha256'],
        'turning_events': ['id', 'occurred_at', 'exited_at', 'session_id', 'camera_id', 'track_id',
                           'configuration_id', 'source_track_id', 'route', 'from_approach', 'to_approach',
                           'turn', 'observed_label', 'study_class', 'reference_id', 'config_sha256'],
        'assessments': ['id', 'session_id', 'camera_id', 'source_track_id', 'assessment_status', 'study_class',
                        'payload_sha256', 'completed_at', 'bundle_id', 'taxonomy_version'],
    }
    if version == 3:
        columns['speed_measurements'] = ['id', 'created_at', 'camera_id', 'session_id', 'source_track_id',
            'source_epoch', 'calibration_id', 'calculation_sha256', 'direction', 'observed_label',
            'speed_kmh', 'elapsed_seconds', 'payload_sha256', 'evidence', 'time_basis', 'test_only', 'field_accepted']
        columns['speed_summary'] = ['camera_id', 'session_id', 'calculation_sha256', 'direction', 'time_basis',
            'sample_count', 'mean_kmh', 'p85_kmh', 'percentile_convention', 'speed_type', 'sample_unit',
            'test_only', 'field_accepted']
    sid = str(UUID(int=9700 + version))
    directory = root / 'data' / 'studies' / document['study_id'] / 'snapshots' / sid
    directory.mkdir(parents=True)
    entries = []
    for name, fields in columns.items():
        population = sorted(rows, key=lambda row: row['id']) if name == 'events' else []
        content = b''.join(json.dumps(row, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                                     allow_nan=False).encode('utf-8') + b'\n' for row in population)
        (directory / (name + '.jsonl')).write_bytes(content)
        order = ['camera_id', 'session_id', 'calculation_sha256', 'direction'] if name == 'speed_summary' else ['id']
        entries.append({'name': name, 'columns': fields, 'rows': len(population), 'bytes': len(content),
                        'sha256': hashlib.sha256(content).hexdigest(), 'order': order})
    counts = {'events': len(rows), 'turning_events': 0, 'assessments': 0}
    if version == 3:
        counts['speed_measurements'] = 0
    provenance = {'authoritative': True, 'synthetic': True, 'scope': 'Frozen historical inventory ONLY'}
    manifest = {'schema_version': version, 'storage': 'jsonl_spool', 'snapshot_id': sid,
        'study_id': document['study_id'], 'revision': document['revision'], 'input_sha256': digest(document),
        'selection': document['source_selection'], 'timezone': document['timezone'],
        'created_at': '2026-11-15T00:00:00Z', 'tables': entries, 'counts': counts,
        'provenance': provenance, 'peaks': [], 'field_acceptance': False}
    path = directory / 'manifest.json'
    path.write_bytes(canonical(manifest))
    hashed = hashlib.sha256(path.read_bytes()).hexdigest()
    descriptor = {key: manifest[key] for key in ('schema_version', 'storage', 'snapshot_id', 'study_id',
                  'revision', 'input_sha256', 'counts', 'peaks')}
    descriptor.update(manifest_ref=path.relative_to(root).as_posix(), manifest_sha256=hashed,
                      provenance={**provenance, 'snapshot_sha256': hashed})
    return descriptor


class PolicyContractTests(unittest.TestCase):
    def test_schema1_keeps_exact_canonical_document_and_rejects_implicit_upgrade(self):
        document = study(configured=False)
        literal = {'schema_version': 1, 'study_id': '00000000-0000-0000-0000-00000000238c',
            'revision': 1, 'name': 'Synthetic comparison ONLY', 'site': 'No field evidence',
            'timezone': 'Asia/Dubai', 'data_kind': 'synthetic',
            'protocol': {'version': 'draft-v1', 'approved_by': None, 'approved_at': None,
                         'time_tolerance_seconds': None, 'thresholds': None},
            'permissions': [], 'references': [], 'predictions': [], 'recording_segments': [],
            'calibrations': [], 'speed_samples': [],
            'survey': {'start': None, 'end': None, 'approved_by': None, 'approved_at': None, 'required_hours': 72},
            'source_selection': {'camera_ids': ['00000000-0000-0000-0000-00000000238d'],
                'start': '2026-11-08T20:00:00Z', 'end': '2026-11-16T20:00:00Z'},
            'readiness_request': None}
        self.assertEqual(document, literal)
        expected = json.dumps(literal, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                              allow_nan=False).encode('utf-8')
        self.assertEqual(validate_study(document), literal)
        self.assertEqual(canonical(validate_study(document)), expected)
        self.assertNotIn('day_comparison', document)
        self.assertEqual(new_study('Old default', 'Old site')['schema_version'], 1)
        document['day_comparison'] = policy()
        with self.assertRaises(ValueError):
            validate_study(document)

    def test_schema2_requires_explicit_policy_and_preserves_caller_order_and_identity(self):
        document = study()
        before = canonical(document)
        validated = validate_study(document)
        self.assertEqual(canonical(validated), before)
        validated['day_comparison']['excluded_local_dates'].append('2026-11-11')
        self.assertEqual(document['day_comparison']['excluded_local_dates'], [])
        del document['day_comparison']
        with self.assertRaises(ValueError):
            validate_study(document)

    def test_policy_rejects_invalid_versions_membership_dates_and_unknown_fields(self):
        invalid = [
            {'schema_version': True}, {'schema_version': 2}, {'weekday_iso_days': []},
            {'weekday_iso_days': [True, 2, 3, 4, 5]}, {'weekday_iso_days': [0, 2, 3, 4, 5]},
            {'weekend_iso_days': [6, 8]}, {'weekday_iso_days': [2, 1, 3, 4, 5]},
            {'weekday_iso_days': [1, 1, 2, 3, 4, 5]}, {'weekend_iso_days': [5, 6, 7]},
            {'weekday_iso_days': [1, 2, 3, 4]}, {'weekend_iso_days': '6,7'},
            {'excluded_local_dates': ['2026-02-30']}, {'excluded_local_dates': ['2026-1-01']},
            {'excluded_local_dates': ['2026-11-11', '2026-11-09']},
            {'excluded_local_dates': ['2026-11-11', '2026-11-11']},
            {'excluded_local_dates': [None]}, {'timezone': 'UTC'}, {'approved': True},
        ]
        for changes in invalid:
            with self.subTest(changes=changes):
                document = study()
                document['day_comparison'] = policy(**changes)
                with self.assertRaises(ValueError):
                    validate_study(document)
        for bad in (None, [], True):
            document = study()
            document['day_comparison'] = bad
            with self.subTest(policy=bad), self.assertRaises(ValueError):
                validate_study(document)


class ComparisonExportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.serial = 0

    def export(self, document=None, rows=None, *, version=2, limit=1048575, descriptor=None):
        document = study() if document is None else document
        rows = events() if rows is None else rows
        descriptor = snapshot(self.root, document, rows, version=version) if descriptor is None else descriptor
        evaluation = evaluate_study(document, self.root, {'snapshot': descriptor})
        self.serial += 1
        package = self.root / ('package-' + str(self.serial))
        manifest = build_package(document, evaluation, package, project_root=self.root, sheet_row_limit=limit)
        return package, manifest, descriptor, evaluation

    def compute(self, document=None, rows=None):
        document = study() if document is None else document
        rows = events() if rows is None else rows
        document = copy.deepcopy(document)
        document['source_selection']['camera_ids'] = sorted({row['camera_id'] for row in rows})
        descriptor = snapshot(self.root, document, rows)
        manifest = json.loads((self.root / descriptor['manifest_ref']).read_bytes())
        entry = next(item for item in manifest['tables'] if item['name'] == 'events')
        self.serial += 1
        accumulator = ComparisonAccumulator(self.root / ('compare-' + str(self.serial) + '.sqlite'),
            document, descriptor, entry['sha256'], entry['rows'])
        try:
            for row in rows:
                accumulator.add_event(row)
            accumulator.finalize()
            tables = {name: list(accumulator.rows(name)) for name in
                      ('comparison_daily', 'comparison_summary', 'comparison_status')}
            for name, table in tables.items():
                self.assertEqual(accumulator.count(name), len(table))
            return tables, dict(accumulator.bindings)
        finally:
            accumulator.close()

    def summary(self, tables, kind, **source):
        selected = [row for row in tables['comparison_summary'] if row['day_kind'] == kind
                    and all(row[key] == value for key, value in source.items())]
        self.assertEqual(len(selected), 1)
        return selected[0]

    def dates(self, value):
        return json.loads(value) if isinstance(value, str) else value

    def test_g1_literal_totals_dates_denominators_means_and_comparison_direction(self):
        tables, _ = self.compute()
        weekday = self.summary(tables, 'weekday')
        weekend = self.summary(tables, 'weekend')
        self.assertEqual((weekday['observed_passages'], weekday['contributing_date_count'],
                          weekday['mean_observed_passages_per_contributing_date']), (6, 2, 3))
        self.assertEqual((weekend['observed_passages'], weekend['contributing_date_count'],
                          weekend['mean_observed_passages_per_contributing_date']), (4, 2, 2))
        self.assertEqual(self.dates(weekday['contributing_dates']), ['2026-11-09', '2026-11-11'])
        self.assertEqual(self.dates(weekend['contributing_dates']), ['2026-11-14', '2026-11-15'])
        for row in (weekday, weekend):
            self.assertEqual(row['absolute_difference'], -1)
            self.assertAlmostEqual(row['relative_change_ratio'], -1 / 3)
            self.assertAlmostEqual(row['relative_change_percent'], -100 / 3)
            self.assertIsNone(row['verified_full_day_count'])
            self.assertEqual(row['coverage'], 'not_certified')
            self.assertEqual(row['status'], 'descriptive_partial')
            self.assertIn('2026-11-10', self.dates(row['unrepresented_local_dates']))
        self.assertEqual(len(tables['comparison_daily']), 4)

    def test_unequal_date_denominators_do_not_average_sums_or_weight_by_frames(self):
        rows = events([('2026-11-09T08:00:00Z', 2, {}), ('2026-11-11T08:00:00Z', 4, {}),
                       ('2026-11-14T08:00:00Z', 1, {}), ('2026-11-15T08:00:00Z', 3, {}),
                       ('2026-11-16T08:00:00Z', 2, {})])
        tables, _ = self.compute(rows=rows)
        weekday = self.summary(tables, 'weekday')
        weekend = self.summary(tables, 'weekend')
        self.assertEqual((weekday['observed_passages'], weekday['contributing_date_count']), (8, 3))
        self.assertAlmostEqual(weekday['mean_observed_passages_per_contributing_date'], 8 / 3)
        self.assertEqual((weekend['observed_passages'], weekend['contributing_date_count']), (4, 2))
        self.assertAlmostEqual(weekend['absolute_difference'], -2 / 3)
        self.assertAlmostEqual(weekend['relative_change_ratio'], -0.25)
        self.assertAlmostEqual(weekend['relative_change_percent'], -25)

    def test_excluded_date_retains_four_passages_but_changes_only_comparison_denominator(self):
        document = study()
        document['day_comparison']['excluded_local_dates'] = ['2026-11-11']
        tables, _ = self.compute(document)
        weekday = self.summary(tables, 'weekday')
        weekend = self.summary(tables, 'weekend')
        self.assertEqual((weekday['observed_passages'], weekday['contributing_date_count'],
                          weekday['mean_observed_passages_per_contributing_date']), (2, 1, 2))
        self.assertEqual((weekend['observed_passages'], weekend['contributing_date_count'],
                          weekend['mean_observed_passages_per_contributing_date']), (4, 2, 2))
        for row in (weekday, weekend):
            self.assertEqual((row['selected_passages'], row['included_passages'], row['excluded_passages']), (10, 6, 4))
            self.assertEqual((row['absolute_difference'], row['relative_change_ratio']), (0, 0))
            self.assertEqual(self.dates(row['excluded_local_dates']), ['2026-11-11'])
        excluded = next(row for row in tables['comparison_daily'] if row['local_date'] == '2026-11-11')
        self.assertEqual(excluded['observed_passages'], 4)
        self.assertIs(excluded['excluded'], True)
        self.assertEqual(excluded['exclusion_reason'], 'configured_excluded_local_date')
        package, manifest, _, _ = self.export(document)
        self.assertEqual(manifest['reconciliation']['passages'], 10)
        self.assertEqual(manifest['reconciliation']['volume_totals_by_interval'], {'15': 10, '60': 10, '1440': 10})
        self.assertEqual(len(csv_table(package, manifest, 'raw_passages')), 10)

    def test_every_source_coordinate_remains_separate_without_pooling_or_physical_deduplication(self):
        changes = [{'camera_id': str(UUID(int=9501))}, {'line_id': str(UUID(int=9502))},
                   {'line_version': 2}, {'line_config_sha256': 'c' * 64},
                   {'context_sha256': 'd' * 64}, {'direction': 'positive_to_negative'}]
        groups = [('2026-11-09T08:00:00Z', 2, {}), ('2026-11-11T08:00:00Z', 4, {}),
                  ('2026-11-14T08:00:00Z', 1, {}), ('2026-11-15T08:00:00Z', 3, {})]
        for change in changes:
            groups.extend([('2026-11-09T08:00:00Z', 9, change), ('2026-11-14T08:00:00Z', 5, change)])
        tables, _ = self.compute(rows=events(groups))
        self.assertEqual(len(tables['comparison_summary']), 14)
        self.assertEqual(len({row['source_group'] for row in tables['comparison_summary']}), 7)
        for change in changes:
            # Every variant differs in exactly one identity coordinate.
            weekday = self.summary(tables, 'weekday', **change)
            weekend = self.summary(tables, 'weekend', **change)
            self.assertEqual((weekday['observed_passages'], weekday['contributing_date_count'],
                              weekday['mean_observed_passages_per_contributing_date']), (9, 1, 9))
            self.assertEqual((weekend['observed_passages'], weekend['contributing_date_count'],
                              weekend['mean_observed_passages_per_contributing_date']), (5, 1, 5))
            self.assertEqual(weekend['absolute_difference'], -4)
            self.assertAlmostEqual(weekend['relative_change_ratio'], -4 / 9)

    def test_utc_date_is_not_local_day_and_dst_repeated_hour_is_one_contributing_date(self):
        document = study(zone='America/New_York')
        document['source_selection'].update(start='2026-10-31T04:00:00Z', end='2026-11-03T05:00:00Z')
        rows = events([('2026-11-01T05:30:00Z', 1, {}), ('2026-11-01T06:30:00Z', 1, {}),
                       ('2026-11-02T04:30:00Z', 1, {}), ('2026-11-02T05:00:00Z', 1, {})])
        tables, _ = self.compute(document, rows)
        weekend = self.summary(tables, 'weekend')
        weekday = self.summary(tables, 'weekday')
        self.assertEqual((weekend['observed_passages'], weekend['contributing_date_count'],
                          weekend['mean_observed_passages_per_contributing_date']), (3, 1, 3))
        self.assertEqual(self.dates(weekend['contributing_dates']), ['2026-11-01'])
        self.assertEqual((weekday['observed_passages'], weekday['contributing_date_count']), (1, 1))
        self.assertEqual(self.dates(weekday['contributing_dates']), ['2026-11-02'])
        self.assertIsNone(weekend['verified_full_day_count'])

    def test_local_midnight_half_open_selection_and_partial_boundary_are_explicit(self):
        document = study()
        document['source_selection'].update(start='2026-11-13T20:00:00Z', end='2026-11-15T20:00:00Z')
        rows = events([('2026-11-13T20:00:00Z', 2, {}), ('2026-11-15T19:59:59Z', 1, {})])
        tables, bindings = self.compute(document, rows)
        daily = {row['local_date']: row['observed_passages'] for row in tables['comparison_daily']}
        self.assertEqual(daily, {'2026-11-14': 2, '2026-11-15': 1})
        self.assertEqual(bindings['selection_start_inclusive'], '2026-11-13T20:00:00Z')
        self.assertEqual(bindings['selection_end_exclusive'], '2026-11-15T20:00:00Z')
        self.assertTrue(all(row['selection_boundary_partial'] is False for row in tables['comparison_daily']))
        for stamp in ('2026-11-13T19:59:59Z', '2026-11-15T20:00:00Z'):
            with self.subTest(stamp=stamp), self.assertRaisesRegex(ValueError, 'outside.*selection'):
                self.compute(document, events([(stamp, 1, {})]))
        document['source_selection'].update(start='2026-11-13T20:05:00Z', end='2026-11-14T20:10:00Z')
        tables, _ = self.compute(document, events([('2026-11-13T20:06:00Z', 1, {}),
                                                 ('2026-11-14T20:09:00Z', 1, {})]))
        self.assertTrue(all(row['selection_boundary_partial'] is True for row in tables['comparison_daily']))
        self.assertTrue(all(row['coverage'] == 'not_certified' for row in tables['comparison_daily']))

    def test_changed_explicit_calendar_not_locale_defaults_controls_friday_membership(self):
        document = study()
        rows = events([('2026-11-13T08:00:00Z', 7, {}), ('2026-11-14T08:00:00Z', 1, {})])
        original, _ = self.compute(document, rows)
        self.assertEqual(self.summary(original, 'weekday')['observed_passages'], 7)
        document['day_comparison'] = policy(weekday_iso_days=[1, 2, 3, 4], weekend_iso_days=[5, 6, 7])
        changed, _ = self.compute(document, rows)
        self.assertEqual(self.summary(changed, 'weekday')['contributing_date_count'], 0)
        self.assertEqual(self.summary(changed, 'weekend')['observed_passages'], 8)
        self.assertEqual(self.summary(changed, 'weekend')['contributing_date_count'], 2)

    def test_missing_weekend_short_partial_cohort_and_empty_never_manufacture_zero_dates(self):
        for groups, expected in [([('2026-11-09T08:00:00Z', 2, {}), ('2026-11-11T08:00:00Z', 4, {})], (6, 2, 3)),
                                 ([('2026-11-09T08:00:00Z', 1, {})], (1, 1, 1))]:
            with self.subTest(groups=groups):
                tables, _ = self.compute(rows=events(groups))
                weekday = self.summary(tables, 'weekday')
                weekend = self.summary(tables, 'weekend')
                self.assertEqual((weekday['observed_passages'], weekday['contributing_date_count'],
                                  weekday['mean_observed_passages_per_contributing_date']), expected)
                self.assertEqual(weekend['contributing_date_count'], 0)
                self.assertIsNone(weekend['mean_observed_passages_per_contributing_date'])
                self.assertEqual(self.dates(weekend['contributing_dates']), [])
                self.assertEqual(weekday['status'], 'insufficient_period')
                self.assertIsNone(weekday['absolute_difference'])
                self.assertIsNone(weekday['relative_change_ratio'])
                self.assertIsNone(weekday['verified_full_day_count'])
        tables, _ = self.compute(rows=[])
        self.assertEqual(tables['comparison_daily'], [])
        self.assertEqual(tables['comparison_summary'], [])
        self.assertTrue(tables['comparison_status'])

    def test_unknown_study_classes_are_counted_as_occurrences_without_classifier_claim(self):
        rows = events()
        for row, classification in zip(rows, [None, 'LV', 'MV', 'HV', 'MC', None, 'LV', 'MV', 'HV', 'MC']):
            row['study_class'] = classification
        tables, _ = self.compute(rows=rows)
        self.assertEqual(self.summary(tables, 'weekday')['observed_passages'], 6)
        self.assertEqual(self.summary(tables, 'weekend')['observed_passages'], 4)
        package, manifest, _, _ = self.export(rows=rows)
        classes = csv_table(package, manifest, 'class_summary')
        self.assertEqual({row['study_class']: int(row['observed_passages']) for row in classes},
                         {'UNKNOWN': 2, 'LV': 2, 'MV': 2, 'HV': 2, 'MC': 2})
        self.assertFalse(manifest['field_acceptance'])

    def test_retained_identity_hash_count_and_source_scope_fail_before_publishing_statistics(self):
        document, rows = study(), events()
        descriptor = snapshot(self.root, document, rows)
        manifest = json.loads((self.root / descriptor['manifest_ref']).read_bytes())
        entry = next(item for item in manifest['tables'] if item['name'] == 'events')
        cases = [('duplicate', [rows[0], rows[0]], entry['sha256'], 10, 'Duplicate passage'),
                 ('incomplete', rows[:-1], entry['sha256'], 10, 'hash/count'),
                 ('wrong-hash', rows, '0' * 64, 10, 'hash/count'),
                 ('wrong-count', rows, entry['sha256'], 9, 'count.*binding|exceeds retained event count'),
                 ('outside-camera', [{**rows[0], 'camera_id': str(UUID(int=9999))}],
                  entry['sha256'], 10, 'outside.*selection'),
                 ('missing-source', [{key: value for key, value in rows[0].items() if key != 'line_id'}],
                  entry['sha256'], 10, 'declared columns')]
        for label, supplied, expected_hash, expected_count, reason in cases:
            with self.subTest(case=label):
                accumulator = None
                try:
                    with self.assertRaisesRegex(ValueError, reason):
                        accumulator = ComparisonAccumulator(self.root / (label + '.sqlite'), document,
                            descriptor, expected_hash, expected_count)
                        for row in supplied:
                            accumulator.add_event(row)
                        accumulator.finalize()
                finally:
                    if accumulator is not None:
                        accumulator.close()

    def test_all_observed_dates_explicitly_excluded_keep_selected_counts_and_null_means(self):
        document = study()
        document['day_comparison']['excluded_local_dates'] = ['2026-11-09', '2026-11-11', '2026-11-14', '2026-11-15']
        tables, _ = self.compute(document)
        self.assertEqual(sum(row['observed_passages'] for row in tables['comparison_daily']), 10)
        self.assertTrue(all(row['excluded'] is True for row in tables['comparison_daily']))
        self.assertEqual(len(tables['comparison_summary']), 2)
        for row in tables['comparison_summary']:
            self.assertEqual((row['selected_passages'], row['included_passages'], row['excluded_passages']), (10, 0, 10))
            self.assertEqual(row['contributing_date_count'], 0)
            self.assertIsNone(row['mean_observed_passages_per_contributing_date'])
            self.assertIsNone(row['relative_change_ratio'])

    def test_schema1_and_historical_snapshot2_3_keep_old_inventory_bytes_and_hashes(self):
        expected_tables = {'raw_passages', 'raw_turning_events', 'raw_assessments', 'volumes',
            'turning_summary', 'peak_eligibility', 'class_summary', 'reference_predictions',
            'reference_inventory', 'recording_segments', 'calibrations', 'speed_inputs', 'speed_results',
            'raw_speed_measurements', 'speed_summary', 'speed_status', 'coverage_results', 'blockers',
            'volume_sources'}
        for version in (2, 3):
            with self.subTest(snapshot_version=version):
                document = study(configured=False)
                descriptor = historical_snapshot(self.root, document, events(), version)
                directory = (self.root / descriptor['manifest_ref']).parent
                before = {path.name: path.read_bytes() for path in directory.iterdir()}
                document_before = canonical(document)
                package, manifest, _, _ = self.export(document, descriptor=descriptor)
                self.assertEqual({row['name'] for row in manifest['tables']}, expected_tables)
                self.assertNotIn('comparison_outputs', manifest)
                self.assertNotIn('day_comparison', json.loads((package / 'study.json').read_bytes()))
                self.assertEqual(set(manifest['six_outputs']), {'volume_tables', 'turning_diagram',
                    'class_summary', 'speed_results', 'final_pdf', 'editable_data'})
                self.assertEqual(manifest['reconciliation']['volume_totals_by_interval'], {'15': 10, '60': 10, '1440': 10})
                self.assertEqual(canonical(document), document_before)
                self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir()}, before)
                self.assertEqual(hashlib.sha256(before['manifest.json']).hexdigest(), descriptor['manifest_sha256'])

    def test_frozen_policy_snapshot_reexport_ignores_later_arrivals_and_rejects_changed_draft(self):
        document = study()
        for version in (2, 3):
            with self.subTest(snapshot_version=version):
                descriptor = historical_snapshot(self.root, document, events(), version)
                package, manifest, _, evaluation = self.export(document, descriptor=descriptor)
                retained = csv_table(package, manifest, 'comparison_summary')
                directory = (self.root / descriptor['manifest_ref']).parent
                before = {path.name: path.read_bytes() for path in directory.iterdir()}
                current = copy.deepcopy(document)
                current['revision'] = 2
                current['day_comparison']['excluded_local_dates'] = ['2026-11-11']
                arrived = events([('2026-11-09T08:00:00Z', 2, {}), ('2026-11-11T08:00:00Z', 4, {}),
                                  ('2026-11-14T08:00:00Z', 1, {}), ('2026-11-15T08:00:00Z', 3, {}),
                                  ('2026-11-16T08:00:00Z', 9, {})])
                snapshot(self.root, current, arrived, version=version)
                # Re-export the original saved identity, not today's edited document.
                again, again_manifest, _, _ = self.export(document, descriptor=descriptor)
                self.assertEqual(csv_table(again, again_manifest, 'comparison_summary'), retained)
                self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir()}, before)
                with self.assertRaises(ValueError):
                    build_package(current, evaluation, self.root / ('bad-evaluation-' + str(version)), project_root=self.root)
                changed_evaluation = evaluate_study(current, self.root, {'snapshot': descriptor})
                with self.assertRaises(ValueError):
                    build_package(current, changed_evaluation, self.root / ('bad-snapshot-' + str(version)), project_root=self.root)
                tampered = copy.deepcopy(document)
                tampered['day_comparison']['weekend_iso_days'] = [5, 6, 7]
                tampered['day_comparison']['weekday_iso_days'] = [1, 2, 3, 4]
                changed_evaluation = evaluate_study(tampered, self.root, {'snapshot': descriptor})
                with self.assertRaises(ValueError):
                    build_package(tampered, changed_evaluation, self.root / ('bad-policy-' + str(version)), project_root=self.root)
                self.assertFalse(any(self.root.glob('bad-*')))

    def test_complete_sharded_csv_workbook_pdf_and_manifest_share_frozen_population(self):
        from openpyxl import load_workbook
        import reportlab.rl_config
        document = study()
        # Disable PDF transport compression only, leaving the actual report content/layout path intact.
        with patch.object(reportlab.rl_config, 'pageCompression', 0):
            package, manifest, descriptor, _ = self.export(document, limit=2)
        expected_bindings = ['comparison_schema_version', 'policy_sha256', 'timezone', 'snapshot_id',
            'snapshot_sha256', 'input_sha256', 'selection_start_inclusive', 'selection_end_exclusive',
            'raw_events_sha256', 'raw_event_count']
        expected_source = ['source_index', 'source_group', 'camera_id', 'line_id', 'line_version',
                           'line_config_sha256', 'context_sha256', 'direction']
        expected_columns = {
            'comparison_daily': expected_source + ['local_date', 'day_kind', 'observed_passages',
                'excluded', 'exclusion_reason', 'selection_boundary_partial', 'coverage'],
            'comparison_summary': expected_source + ['day_kind', 'contributing_dates', 'contributing_date_count',
                'observed_passages', 'mean_observed_passages_per_contributing_date', 'selected_local_dates',
                'unrepresented_local_dates', 'excluded_local_dates', 'selected_passages', 'included_passages',
                'excluded_passages', 'verified_full_day_count', 'coverage', 'status', 'absolute_difference',
                'relative_change_ratio', 'relative_change_percent', 'comparison_reason'],
            'comparison_status': ['state', 'reason', 'policy_version', 'weekday_iso_days', 'weekend_iso_days',
                'configured_excluded_date_count', 'configured_excluded_local_dates_in_selection', 'selected_local_dates',
                'source_count', 'selected_passage_events', 'included_passage_events', 'excluded_passage_events',
                'source_date_rows', 'verified_full_day_count', 'coverage', 'field_accepted', 'mean_definition',
                'comparison_direction', 'relative_reference', 'limitations'],
        }
        self.assertEqual(set(manifest['comparison_outputs']), set(expected_columns))
        self.assertEqual(manifest['day_comparison']['schema_version'], 1)
        self.assertEqual(manifest['day_comparison']['policy_sha256'], digest(document['day_comparison']))
        self.assertEqual(manifest['day_comparison']['raw_event_count'], 10)
        self.assertEqual(manifest['day_comparison']['policy_file'], 'comparison-policy.json')
        self.assertEqual((package / 'comparison-policy.json').read_bytes(), canonical(document['day_comparison']))
        raw_manifest = json.loads((self.root / descriptor['manifest_ref']).read_bytes())
        raw_entry = next(item for item in raw_manifest['tables'] if item['name'] == 'events')
        book = load_workbook(package / 'study.xlsx', read_only=True, data_only=False)
        try:
            for name, expected_count in [('comparison_daily', 4), ('comparison_summary', 2), ('comparison_status', 1)]:
                table = next(item for item in manifest['tables'] if item['name'] == name)
                self.assertEqual(table['columns'], expected_bindings + expected_columns[name])
                csv_rows = csv_table(package, manifest, name)
                self.assertEqual(len(csv_rows), expected_count)
                self.assertEqual(sum(part['rows'] for part in table['parts']), expected_count)
                workbook_count = 0
                workbook_rows = []
                for part in table['parts']:
                    sheet = book[part['sheet']]
                    iterator = sheet.iter_rows(values_only=True)
                    self.assertEqual(list(next(iterator)), table['columns'])
                    data = list(iterator)
                    workbook_rows.extend(dict(zip(table['columns'], row)) for row in data)
                    self.assertEqual(len(data), part['xlsx_data_rows'])
                    workbook_count += len(data)
                self.assertEqual(workbook_count, expected_count)
                for csv_row, excel_row in zip(csv_rows, workbook_rows):
                    for column in table['columns']:
                        value = excel_row[column]
                        if type(value) in (int, float):
                            self.assertEqual(float(csv_row[column]), value, (name, column))
                        else:
                            self.assertEqual(csv_row[column], '' if value is None else str(value), (name, column))
                for row in csv_rows:
                    self.assertEqual(row['policy_sha256'], digest(document['day_comparison']))
                    self.assertEqual(row['snapshot_id'], descriptor['snapshot_id'])
                    self.assertEqual(row['snapshot_sha256'], descriptor['manifest_sha256'])
                    self.assertEqual(row['input_sha256'], digest(document))
                    self.assertEqual(row['raw_events_sha256'], raw_entry['sha256'])
                    self.assertEqual(int(row['raw_event_count']), 10)
                    self.assertEqual(row['timezone'], 'Asia/Dubai')
            daily_table = next(item for item in manifest['tables'] if item['name'] == 'comparison_daily')
            self.assertEqual(len(daily_table['parts']), 2)
        finally:
            book.close()
        for file in manifest['files']:
            self.assertEqual(hashlib.sha256((package / file['name']).read_bytes()).hexdigest(), file['sha256'])
        summary = csv_table(package, manifest, 'comparison_summary')
        self.assertEqual({row['day_kind']: int(row['observed_passages']) for row in summary}, {'weekday': 6, 'weekend': 4})
        self.assertEqual({row['day_kind']: float(row['mean_observed_passages_per_contributing_date']) for row in summary},
                         {'weekday': 3, 'weekend': 2})
        pdf = (package / 'report.pdf').read_bytes()
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertIn(b'Weekday / weekend observed-passage comparison', pdf)
        self.assertIn(b'Partial / not certified.', pdf)
        self.assertIn(b'Preview of at most 100 source/day-kind rows', pdf)
        self.assertFalse(manifest['field_acceptance'])

    def test_pdf_preview_boundary_does_not_truncate_complete_101_source_editable_population(self):
        import reportlab.rl_config
        from openpyxl import load_workbook
        groups = [('2026-11-09T08:00:00Z', 1, {'line_id': str(UUID(int=10000 + index))})
                  for index in range(101)]
        rows = events(groups)
        with patch.object(reportlab.rl_config, 'pageCompression', 0):
            package, manifest, _, _ = self.export(rows=rows, limit=25)
        daily = csv_table(package, manifest, 'comparison_daily')
        summary = csv_table(package, manifest, 'comparison_summary')
        self.assertEqual(len(daily), 101)
        self.assertEqual(len(summary), 202)
        self.assertEqual({row['line_id'] for row in daily}, {str(UUID(int=10000 + index)) for index in range(101)})
        self.assertEqual(sum(int(row['observed_passages']) for row in daily), 101)
        book = load_workbook(package / 'study.xlsx', read_only=True, data_only=False)
        try:
            for name, expected_count in [('comparison_daily', 101), ('comparison_summary', 202)]:
                table = next(item for item in manifest['tables'] if item['name'] == name)
                self.assertEqual(sum(part['rows'] for part in table['parts']), expected_count)
                workbook_count = 0
                for part in table['parts']:
                    iterator = book[part['sheet']].iter_rows(values_only=True)
                    next(iterator)
                    workbook_count += sum(1 for _ in iterator)
                self.assertEqual(workbook_count, expected_count)
        finally:
            book.close()
        self.assertIn(b'Preview of at most 100 source/day-kind rows', (package / 'report.pdf').read_bytes())
        self.assertEqual(manifest['day_comparison']['raw_event_count'], 101)
        self.assertFalse(manifest['field_acceptance'])

    def test_configured_inline_or_blocked_snapshot_is_unavailable_without_pooled_comparison(self):
        document = study()
        for supplied in ({'events': events(), 'turning_events': [], 'assessments': [],
                          'provenance': {'authoritative': True, 'synthetic': True}},
                         {'events': [], 'turning_events': [], 'assessments': [],
                          'provenance': {'authoritative': False}}):
            with self.subTest(authoritative=supplied['provenance']['authoritative']):
                evaluation = evaluate_study(document, self.root, {'snapshot': supplied})
                self.serial += 1
                package = self.root / ('unavailable-' + str(self.serial))
                manifest = build_package(document, evaluation, package, project_root=self.root)
                self.assertEqual(csv_table(package, manifest, 'comparison_daily'), [])
                self.assertEqual(csv_table(package, manifest, 'comparison_summary'), [])
                status = csv_table(package, manifest, 'comparison_status')
                self.assertEqual(len(status), 1)
                self.assertEqual(status[0]['state'], 'unavailable')
                self.assertEqual(status[0]['raw_event_count'], '')
                self.assertEqual(status[0]['coverage'], 'unknown')


class ComparisonScalarControlTests(unittest.TestCase):
    def test_explicit_zero_reference_controls_have_defined_difference_and_undefined_ratio(self):
        # Arithmetic-only supplied scalars; never inserted as absent source-day zeros.
        for reference, target, difference in [(0, 2, 2), (0, 0, 0)]:
            with self.subTest(reference=reference, target=target):
                result = compare_means(reference, target)
                self.assertEqual(result['absolute_difference'], difference)
                self.assertIsNone(result['relative_change_ratio'])
                self.assertIsNone(result['relative_change_percent'])
                self.assertTrue(result['comparison_reason'])
        for reference, target in [(None, 2), (3, None), (None, None)]:
            result = compare_means(reference, target)
            self.assertIsNone(result['absolute_difference'])
            self.assertIsNone(result['relative_change_ratio'])

    def test_invalid_scalar_inputs_are_not_converted_to_available_comparisons(self):
        for invalid in (True, -1, float('nan'), float('inf'), '3'):
            for reference, target in ((invalid, 2), (3, invalid)):
                with self.subTest(reference=reference, target=target), self.assertRaises(ValueError):
                    compare_means(reference, target)


if __name__ == '__main__':
    unittest.main()

