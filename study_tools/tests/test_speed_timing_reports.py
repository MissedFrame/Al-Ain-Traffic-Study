"""Version4 known/unknown populations and retained2/3 compatibility; synthetic only."""
import copy
import csv
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from study_tools.contracts import new_study, canonical, digest
from study_tools.acceptance import evaluate_study
from study_tools.reporting import build_package
from study_tools.spool import SpoolWriter, SpoolReader, BASE_RAW_COLUMNS, speed_summary_rows
from study_tools.speed_reports import (OBSERVATION_SPEED_RAW_COLUMNS, SPEED_TIMING_DIAGNOSTIC_COLUMNS,
    SPEED_SUMMARY_COLUMNS, SPEED_GROUP_COLUMNS)
from study_tools.speed_timing import derive_observation_timing
from study_tools.tests.test_speed_timing import measurement, anchor, CAMERA, SESSION, EPOCH, protocol_hash
from study_tools.tests.test_speed_report_spool import historical_snapshot, snapshot as legacy_snapshot, speed_row

BASIS = 'declared_source_pts_completion_observation_time'
UNKNOWN = 'observation_time_unknown'


def raw(row, *, known=True):
    result = dict.fromkeys(OBSERVATION_SPEED_RAW_COLUMNS)
    result.update(id=row['measurement_id'], created_at='2026-11-15T08:00:00+00:00' if known else '2026-11-14T08:00:10+00:00',
        camera_id=row['camera_id'], session_id=row['session_id'], source_track_id=int(row['track_id'].rsplit(':', 1)[1]),
        source_epoch=row['source_epoch'], calibration_id=row['calibration_id'],
        calculation_sha256=row['calibration']['calculation_sha256'], direction=row['direction'], observed_label=row['label'],
        speed_kmh=row['speed_kmh'], elapsed_seconds=row['elapsed_seconds'], payload_sha256=row['payload_sha256'],
        evidence=copy.deepcopy(row), time_basis=BASIS if known else UNKNOWN, test_only=True, field_accepted=False)
    if known:
        result.update(derive_observation_timing(row, anchor(epoch=row['source_epoch'])))
    else:
        result['timing_reason'] = 'observation_mapping_not_retained'
    return result


def default_known():
    return [raw(measurement(1)), raw(measurement(2, 12, 16)), raw(measurement(3, 13, 15))]


def report_fixture(root, *, known=None, diagnostics=None, document=None):
    known = default_known() if known is None else known
    diagnostics = [raw(measurement(10), known=False), raw(measurement(11), known=False)] if diagnostics is None else diagnostics
    document = new_study('Synthetic timing4 ONLY', 'No field acceptance') if document is None else document
    document.update(data_kind='synthetic', readiness_request=None)
    document['source_selection'] = {'camera_ids': [CAMERA], 'start': '2026-11-14T08:00:00Z', 'end': '2026-11-14T08:01:00Z'}
    writer = SpoolWriter(root, document, schema_version=4)
    try:
        for name, columns in BASE_RAW_COLUMNS.items(): writer.write(name, columns, [], ['id'])
        writer.write('speed_measurements', OBSERVATION_SPEED_RAW_COLUMNS, sorted(known, key=lambda row: row['id']), ['id'])
        writer.write('speed_timing_diagnostics', SPEED_TIMING_DIAGNOSTIC_COLUMNS,
                     sorted(diagnostics, key=lambda row: row['id']), ['id'])
        summaries = []
        if known:
            # Literal fixed G1 oracle; callers changing this population supply another fixture.
            assert len(known) == 3
            summaries = [{key: known[0][key] for key in SPEED_GROUP_COLUMNS} | {
                'time_basis': BASIS, 'sample_count': 3, 'mean_kmh': 11, 'p85_kmh': 15.3,
                'percentile_convention': 'linear_interpolation_(n-1)*0.85', 'speed_type': 'section_average',
                'sample_unit': 'completed_vehicle_traversal', 'test_only': True, 'field_accepted': False}]
        writer.write('speed_summary', SPEED_SUMMARY_COLUMNS, summaries, SPEED_GROUP_COLUMNS)
        descriptor = writer.publish({'authoritative': True, 'synthetic': True,
            'speed_time_basis': BASIS, 'speed_selected_instant': 'section_traversal_completion',
            'speed_timing_precision': 'utc_microsecond_half_even',
            'speed_timing_diagnostic_scope': {'time_basis': 'database_created_at_ingestion_time',
                'camera_ids': [CAMERA], 'start': '2026-11-14T08:00:00Z', 'end': '2026-11-14T08:01:00Z',
                'session_scope': 'all_retained_sessions', 'timing_state': 'all_null',
                'outside_scope': 'not_counted', 'not_observation_denominator': True}}, [])
    finally:
        writer.abort()
    return document, descriptor


def table_rows(package, manifest, name):
    result = []
    for part in next(table for table in manifest['tables'] if table['name'] == name)['parts']:
        with (package / part['name']).open(encoding='utf-8-sig', newline='') as handle:
            result.extend(csv.DictReader(handle))
    return result


class SpeedTimingReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def package(self, document, descriptor, name='package', limit=1048575):
        evaluation = evaluate_study(document, self.root, {'snapshot': descriptor})
        package = self.root / name
        manifest = build_package(document, evaluation, package, project_root=self.root, sheet_row_limit=limit)
        return package, manifest

    def test_schema4_literal_known_statistics_and_diagnostics_are_distinct_populations(self):
        document, descriptor = report_fixture(self.root)
        self.assertEqual(descriptor['schema_version'], 4)
        self.assertEqual(descriptor['counts']['speed_measurements'], 3)
        self.assertEqual(descriptor['counts']['speed_timing_diagnostics'], 2)
        reader = SpoolReader(self.root, document, descriptor)
        known = list(reader.rows('speed_measurements'))
        diagnostic = list(reader.rows('speed_timing_diagnostics'))
        self.assertEqual(sorted(row['observed_at'] for row in known), [
            '2026-11-14T08:00:05.000000Z', '2026-11-14T08:00:06.000000Z', '2026-11-14T08:00:07.000000Z'])
        summary, = list(speed_summary_rows(reader))
        self.assertEqual(summary['sample_count'], 3)
        self.assertEqual(summary['mean_kmh'], 11)
        self.assertAlmostEqual(summary['p85_kmh'], 15.3)
        self.assertEqual(len(diagnostic), 2)
        self.assertTrue(all(row['time_basis'] == UNKNOWN and row['observed_at'] is None for row in diagnostic))
        package, manifest = self.package(document, descriptor)
        self.assertEqual(manifest['reconciliation']['postgresql_speed']['sample_count'], 3)
        self.assertIn('speed_timing_diagnostics', manifest['speed_outputs'])
        self.assertEqual(len(table_rows(package, manifest, 'speed_timing_diagnostics')), 2)
        status, = table_rows(package, manifest, 'speed_status')
        self.assertEqual(int(status['sample_count']), 3)
        self.assertEqual(int(status['diagnostic_unknown_count']), 2)
        self.assertEqual(status['time_basis'], BASIS)
        self.assertTrue(json.loads(status['diagnostic_scope'])['not_observation_denominator'])
        self.assertFalse(manifest['field_acceptance'])

    def test_known_empty_unknown_present_is_not_unavailable_or_zero_speed(self):
        document, descriptor = report_fixture(self.root, known=[])
        package, manifest = self.package(document, descriptor)
        self.assertEqual(table_rows(package, manifest, 'speed_summary'), [])
        status, = table_rows(package, manifest, 'speed_status')
        self.assertEqual(status['state'], 'empty')
        self.assertEqual(int(status['sample_count']), 0)
        self.assertEqual(int(status['diagnostic_unknown_count']), 2)
        self.assertEqual(status['diagnostic_state'], 'unknown_timing_present')

    def test_actual_snapshot4_with_explicit_study2_calendar_exports_honest_empty_passage_comparison(self):
        document = new_study('Synthetic schema2 snapshot4 gate ONLY', 'No field observations')
        document.update(schema_version=2, day_comparison={'schema_version': 1,
            'weekday_iso_days': [1, 2, 3, 4, 5], 'weekend_iso_days': [6, 7], 'excluded_local_dates': []})
        document, descriptor = report_fixture(self.root, document=document)
        self.assertEqual(descriptor['schema_version'], 4)
        self.assertEqual(descriptor['counts']['events'], 0)
        package, manifest = self.package(document, descriptor)
        self.assertEqual(set(manifest['comparison_outputs']), {'comparison_daily', 'comparison_summary', 'comparison_status'})
        self.assertEqual(table_rows(package, manifest, 'comparison_daily'), [])
        self.assertEqual(table_rows(package, manifest, 'comparison_summary'), [])
        status, = table_rows(package, manifest, 'comparison_status')
        self.assertEqual(status['state'], 'empty')
        self.assertEqual(status['reason'], 'no_retained_passage_events')
        self.assertEqual(status['coverage'], 'not_certified')
        self.assertEqual(status['verified_full_day_count'], '')
        self.assertEqual(int(status['raw_event_count']), 0)
        self.assertEqual(status['policy_sha256'], digest(document['day_comparison']))
        self.assertEqual(status['snapshot_sha256'], descriptor['manifest_sha256'])
        self.assertEqual((package/'comparison-policy.json').read_bytes(), canonical(document['day_comparison']))
        self.assertEqual(manifest['day_comparison']['raw_event_count'], 0)
        self.assertEqual(manifest['reconciliation']['postgresql_speed']['sample_count'], 3)
        for file in manifest['files']:
            self.assertEqual(hashlib.sha256((package/file['name']).read_bytes()).hexdigest(), file['sha256'])
        self.assertFalse(manifest['field_acceptance'])

    def test_complete_shards_csv_xlsx_and_pdf_markers_keep_both_bases_and_payloads(self):
        from openpyxl import load_workbook
        import reportlab.rl_config
        document, descriptor = report_fixture(self.root)
        with patch.object(reportlab.rl_config, 'pageCompression', 0):
            package, manifest = self.package(document, descriptor, limit=2)
        expected_ids = sorted(row['id'] for row in default_known())
        known = table_rows(package, manifest, 'raw_speed_measurements')
        self.assertEqual([row['id'] for row in known], expected_ids)
        for row in known:
            self.assertEqual(json.loads(row['evidence'])['payload_sha256'], row['payload_sha256'])
            self.assertEqual(json.loads(row['observation_timing'])['measurement_id'], row['id'])
            self.assertEqual(row['snapshot_sha256'], descriptor['manifest_sha256'])
            self.assertEqual(row['time_basis'], BASIS)
        book = load_workbook(package / 'study.xlsx', read_only=True, data_only=False)
        try:
            for name, expected_count in [('raw_speed_measurements', 3), ('speed_timing_diagnostics', 2), ('speed_summary', 1)]:
                table = next(table for table in manifest['tables'] if table['name'] == name)
                csv_rows = table_rows(package, manifest, name)
                excel_rows = []
                for part in table['parts']:
                    iterator = book[part['sheet']].iter_rows(values_only=True)
                    columns = next(iterator)
                    self.assertEqual(list(columns), table['columns'])
                    excel_rows.extend(dict(zip(columns, values)) for values in iterator)
                self.assertEqual(len(excel_rows), expected_count)
                for text, excel in zip(csv_rows, excel_rows):
                    for key, value in excel.items():
                        if type(value) in (int, float): self.assertEqual(float(text[key]), value)
                        else: self.assertEqual(text[key], '' if value is None else str(value))
            self.assertEqual([part['rows'] for part in next(t for t in manifest['tables'] if t['name'] == 'raw_speed_measurements')['parts']], [2, 1])
        finally:
            book.close()
        for file in manifest['files']:
            self.assertEqual(hashlib.sha256((package/file['name']).read_bytes()).hexdigest(), file['sha256'])
        pdf = (package/'report.pdf').read_bytes()
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertIn(b'Observation', pdf)
        self.assertIn(b'diagnostic', pdf.lower())

    def test_writer_rejects_projection_tamper_and_reader_rejects_missing_diagnostic_inventory(self):
        rows = default_known()
        rows[0]['observed_at'] = '2026-11-14T08:00:08.000000Z'
        with self.assertRaises(ValueError): report_fixture(self.root, known=rows)
        document, descriptor = report_fixture(self.root)
        path = self.root / descriptor['manifest_ref']
        value = json.loads(path.read_bytes())
        value['tables'] = [table for table in value['tables'] if table['name'] != 'speed_timing_diagnostics']
        path.write_bytes(canonical(value))
        hashed = hashlib.sha256(path.read_bytes()).hexdigest()
        descriptor['manifest_sha256'] = hashed
        descriptor['provenance']['snapshot_sha256'] = hashed
        with self.assertRaises(ValueError): SpoolReader(self.root, document, descriptor)

    def test_real_historical2_and3_keep_original_basis_inventory_and_bytes(self):
        for version in (2, 3):
            with self.subTest(version=version):
                document, descriptor = historical_snapshot(self.root) if version == 2 else legacy_snapshot(self.root, [speed_row()])
                path = self.root / descriptor['manifest_ref']
                before = path.read_bytes()
                package, manifest = self.package(document, descriptor, name='history-'+str(version))
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual((package/'snapshot-manifest.json').read_bytes(), before)
                self.assertNotIn('speed_timing_diagnostics', manifest['speed_outputs'])
                status, = table_rows(package, manifest, 'speed_status')
                self.assertEqual(status['time_basis'], 'database_created_at_ingestion_time')
                if version == 2:
                    self.assertEqual(status['state'], 'not_captured')
                    self.assertEqual(status['sample_count'], '')
                else:
                    self.assertEqual(int(status['sample_count']), 1)
                    self.assertEqual(len(table_rows(package, manifest, 'raw_speed_measurements')), 1)

    def test_retained4_reexport_after_other_snapshot_preserves_exact_rows_and_bindings(self):
        document, descriptor = report_fixture(self.root)
        package, manifest = self.package(document, descriptor)
        original_rows = {name: table_rows(package, manifest, name) for name in
                         ('raw_speed_measurements', 'speed_timing_diagnostics', 'speed_summary')}
        path = self.root / descriptor['manifest_ref']
        before = path.read_bytes()
        report_fixture(self.root, known=[], diagnostics=[])
        again, current = self.package(document, descriptor, name='again')
        self.assertEqual({name: table_rows(again, current, name) for name in original_rows}, original_rows)
        self.assertEqual(path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
