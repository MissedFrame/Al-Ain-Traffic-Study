"""Bounded PostgreSQL speed evaluation derived only from immutable saved evidence."""
from study_tools.spool import (SpoolReader, SnapshotIntegrityError, speed_summary_rows,
    SPEED_TIME_BASIS, SPEED_GROUP_COLUMNS, PERCENTILE_CONVENTION)
from study_tools.speed_reports import speed_time_basis, timing_report_metadata


def compute_postgresql_speed(document,snapshot,project_root=None):
    result={'state':'blocked','source':'postgresql_speed_measurements','time_basis':speed_time_basis(4 if (snapshot or {}).get('schema_version')==4 else 3),
        'sample_count':None,'population_count':None,'summary_table':'speed_summary',
        'grouping_columns':list(SPEED_GROUP_COLUMNS),'percentile_convention':PERCENTILE_CONVENTION,
        'test_only':True,'field_accepted':False,'blockers':[]}
    result.update(timing_report_metadata(snapshot or {}))
    if not snapshot or snapshot.get('provenance',{}).get('authoritative') is not True:
        result['blockers']=list((snapshot or {}).get('provenance',{}).get('blockers') or ['postgres_snapshot_unavailable'])
        return result
    if snapshot.get('storage')!='jsonl_spool':
        result.update(state='not_captured',blockers=['postgres_speed_not_captured_in_snapshot'])
        return result
    reader=SpoolReader(project_root,document,snapshot)
    result.update(timing_report_metadata(snapshot,reader.entries['speed_timing_diagnostics']['rows'] if snapshot['schema_version']==4 else None))
    if snapshot['schema_version']==2:
        result.update(state='not_captured',blockers=['postgres_speed_not_captured_in_snapshot'])
        return result
    samples=populations=0
    for row in speed_summary_rows(reader):
        samples+=row['sample_count'];populations+=1
    if samples!=snapshot['counts']['speed_measurements'] or populations!=reader.entries['speed_summary']['rows']:
        raise SnapshotIntegrityError('PostgreSQL speed evaluation count mismatch')
    result.update(state='exploratory' if samples else 'empty',sample_count=samples,population_count=populations,
        blockers=['independent_distance_calibration_and_source_time_validation_required'] if samples else ['selected_postgres_speed_measurements_empty'])
    return result
