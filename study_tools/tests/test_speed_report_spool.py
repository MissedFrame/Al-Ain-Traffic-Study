"""Independent retained-speed contracts; generated fixtures are never field evidence."""
from copy import deepcopy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from uuid import UUID

from study_tools.contracts import canonical, digest, new_study
from study_tools.speed_tracker import SpeedTracker
from study_tools.spool import (
    BASE_RAW_COLUMNS, SPEED_GROUP_COLUMNS, SPEED_RAW_COLUMNS, SPEED_SUMMARY_COLUMNS,
    SPEED_TIME_BASIS, PERCENTILE_CONVENTION, SpoolWriter, SpoolReader,
    SnapshotIntegrityError, speed_summary_rows, validate_row,
)

CAMERA = str(UUID(int=100))
SESSION = str(UUID(int=101))
STAMP = '2026-11-10T12:00:00+00:00'


def speed_row(*, camera=CAMERA, session=SESSION, track=1, step=1, reverse=False,
              distance=10, epoch='old-source-pts'):
    """Generate real producer evidence; step1 gives exactly 10m / 2s =18km/h."""
    producer = SpeedTracker({'id':'test-section', 'version':1, 'distance_m':distance,
        'gate_a':[[.125,.25],[.875,.25]], 'gate_b':[[.125,.75],[.875,.75]],
        'max_gap_s':10, 'max_traversal_s':30})
    measurements = []
    for frame,y in enumerate((.875,.625,.375,.125) if reverse else (.125,.375,.625,.875),1):
        source = {'epoch':epoch, 'pts':int((frame-1)*Fraction(step)*24000),
                  'time_base_num':1, 'time_base_den':24000}
        value = producer.observe_frame(camera_id=camera,session_id=session,frame_id=frame,
            source_time=source,boxes=[{'track_id':f'{session}:{track}','label':'car',
                'box':[.45,y-.05,.55,y],'observed':True,'confirmed':True}])
        measurements.extend(value['measurements'])
    if len(measurements)!=1:raise AssertionError('Fixture requires one traversal')
    evidence=json.loads(json.dumps(measurements[0]))
    return {'id':evidence['measurement_id'],'created_at':STAMP,'camera_id':camera,
        'session_id':session,'source_track_id':track,'source_epoch':epoch,
        'calibration_id':evidence['calibration_id'],
        'calculation_sha256':evidence['calibration']['calculation_sha256'],
        'direction':evidence['direction'],'observed_label':evidence['label'],
        'speed_kmh':evidence['speed_kmh'],'elapsed_seconds':evidence['elapsed_seconds'],
        'payload_sha256':evidence['payload_sha256'],'evidence':evidence,
        'time_basis':SPEED_TIME_BASIS,'test_only':True,'field_accepted':False}


def expected_summaries(rows):
    """Test oracle derives arithmetic from rational source durations, not stored speed."""
    groups={}
    for row in rows:
        evidence=row['evidence']
        a,b=(Fraction(c['source_seconds_rational']) for c in evidence['crossings'])
        speed=Fraction(18,5)*Fraction(str(evidence['distance_m']))/(b-a)
        groups.setdefault(tuple(row[k] for k in SPEED_GROUP_COLUMNS),[]).append(speed)
    result=[]
    for group,values in sorted(groups.items()):
        # The persisted convention uses the incumbent floating rank (n-1)*0.85.
        # Keep that representation, while deriving the speeds independently.
        values.sort();rank=(len(values)-1)*.85;lo=int(rank)
        hi=min(lo+1,len(values)-1)
        result.append({**dict(zip(SPEED_GROUP_COLUMNS,group)),'time_basis':SPEED_TIME_BASIS,
            'sample_count':len(values),'mean_kmh':float(sum(values)/len(values)),
            'p85_kmh':float(values[lo])+(rank-lo)*float(values[hi]-values[lo]),
            'percentile_convention':PERCENTILE_CONVENTION,'speed_type':'section_average',
            'sample_unit':'completed_vehicle_traversal','test_only':True,'field_accepted':False})
    return result


def snapshot(root, rows=(), summaries=None):
    study=new_study('Generated speed regression ONLY','No field evidence')
    study['data_kind']='synthetic';study['readiness_request']=None
    study['source_selection']={'camera_ids':sorted({CAMERA,*[r['camera_id'] for r in rows]}),
        'start':'2026-11-10T00:00:00+00:00','end':'2026-11-11T00:00:00+00:00'}
    writer=SpoolWriter(root,study)
    try:
        for kind,columns in BASE_RAW_COLUMNS.items():writer.write(kind,columns,[],['id'])
        writer.write('speed_measurements',SPEED_RAW_COLUMNS,sorted(rows,key=lambda r:r['id']),['id'])
        writer.write('speed_summary',SPEED_SUMMARY_COLUMNS,
            expected_summaries(rows) if summaries is None else summaries,SPEED_GROUP_COLUMNS)
        descriptor=writer.publish({'state':'read_only_snapshot','authoritative':True,
            'transaction':'repeatable_read_read_only'},[])
    finally:writer.abort()
    return study,descriptor


def historical_snapshot(root):
    """Frozen v2 inventory, deliberately independent of current writer/RAW_COLUMNS."""
    columns={
        'events':['id','occurred_at','session_id','camera_id','track_id','line_id','source_track_id','direction','line_version','line_config_sha256','observed_label','route','study_class','reference_id','context_sha256'],
        'turning_events':['id','occurred_at','exited_at','session_id','camera_id','track_id','configuration_id','source_track_id','route','from_approach','to_approach','turn','observed_label','study_class','reference_id','config_sha256'],
        'assessments':['id','session_id','camera_id','source_track_id','assessment_status','study_class','payload_sha256','completed_at','bundle_id','taxonomy_version']}
    study=new_study('Historical fixture','No field evidence');study['readiness_request']=None
    sid=str(UUID(int=999));directory=root/'data'/'studies'/study['study_id']/'snapshots'/sid
    directory.mkdir(parents=True)
    entries=[]
    for name,fields in columns.items():
        (directory/(name+'.jsonl')).write_bytes(b'')
        entries.append({'name':name,'columns':fields,'rows':0,'bytes':0,
            'sha256':hashlib.sha256(b'').hexdigest(),'order':['id']})
    manifest={'schema_version':2,'storage':'jsonl_spool','snapshot_id':sid,
        'study_id':study['study_id'],'revision':study['revision'],'input_sha256':digest(study),
        'selection':study['source_selection'],'timezone':study['timezone'],'created_at':STAMP,
        'tables':entries,'counts':dict.fromkeys(columns,0),
        'provenance':{'state':'read_only_snapshot','authoritative':True},'peaks':[],
        'field_acceptance':False}
    path=directory/'manifest.json';path.write_bytes(canonical(manifest))
    sha=hashlib.sha256(path.read_bytes()).hexdigest()
    descriptor={k:manifest[k] for k in ('schema_version','storage','snapshot_id','study_id',
        'revision','input_sha256','counts','peaks')}
    descriptor.update(manifest_ref=path.relative_to(root).as_posix(),manifest_sha256=sha,
        provenance={**manifest['provenance'],'snapshot_sha256':sha})
    return study,descriptor


def rebind_manifest(root, descriptor, mutate):
    path=root/descriptor['manifest_ref'];manifest=json.loads(path.read_bytes());mutate(manifest)
    path.write_bytes(canonical(manifest));sha=hashlib.sha256(path.read_bytes()).hexdigest()
    descriptor['manifest_sha256']=sha;descriptor['provenance']['snapshot_sha256']=sha


class SpeedSpoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)

    def test_exact_known_arithmetic_roundtrip_preserves_sha_ids_and_evidence(self):
        rows=[speed_row(track=i,step=step) for i,step in enumerate((1,Fraction(1,2),Fraction(1,4)),1)]
        study,desc=snapshot(self.root,rows);reader=SpoolReader(self.root,study,desc)
        self.assertEqual(desc['schema_version'],3)
        self.assertEqual(list(reader.rows('speed_measurements')),sorted(rows,key=lambda r:r['id']))
        summary,=list(speed_summary_rows(reader))
        self.assertEqual(summary['sample_count'],3)
        self.assertAlmostEqual(summary['mean_kmh'],42)
        self.assertAlmostEqual(summary['p85_kmh'],61.2)
        self.assertEqual(summary['time_basis'],SPEED_TIME_BASIS)
        self.assertTrue(summary['test_only']);self.assertFalse(summary['field_accepted'])

    def test_every_group_coordinate_keeps_a_distinct_population(self):
        rows=[speed_row(),speed_row(camera=str(UUID(int=200))),
            speed_row(session=str(UUID(int=201))),speed_row(distance=20,track=2),speed_row(reverse=True)]
        study,desc=snapshot(self.root,rows);groups=list(speed_summary_rows(SpoolReader(self.root,study,desc)))
        self.assertEqual(len(groups),5);self.assertEqual({r['sample_count'] for r in groups},{1})
        self.assertEqual({r['mean_kmh'] for r in groups},{18,36})
        self.assertTrue(all(r['p85_kmh']==r['mean_kmh'] for r in groups))
        self.assertEqual(len({tuple(r[k] for k in SPEED_GROUP_COLUMNS) for r in groups}),5)

    def test_valid_evidence_cannot_hide_mismatched_stored_projection(self):
        row=speed_row()
        changes={'id':'f'*64,'camera_id':str(UUID(int=200)),'session_id':str(UUID(int=201)),
            'source_track_id':2,'source_epoch':'different','calibration_id':'different',
            'calculation_sha256':'f'*64,'direction':'b_to_a','observed_label':'truck',
            'speed_kmh':19.,'elapsed_seconds':3.,'payload_sha256':'f'*64}
        for key,value in changes.items():
            with self.subTest(column=key),self.assertRaisesRegex(ValueError,'binding'):
                validate_row('speed_measurements',row|{key:value},SPEED_RAW_COLUMNS)

    def test_disk_accumulation_matches_established_python_sum_precision(self):
        from study_tools.speed_reports import SpeedAccumulator
        accumulator=SpeedAccumulator(self.root/'precision.sqlite');self.addCleanup(accumulator.close)
        base=speed_row()
        for i in range(20000):
            accumulator.add(base|{'id':format(i,'064x'),'speed_kmh':.1 if i<10000 else 80.3})
        summary,=list(accumulator.rows())
        self.assertEqual(summary['sample_count'],20000)
        self.assertEqual(summary['mean_kmh'],40.2)
        self.assertEqual(summary['p85_kmh'],80.3)

    def test_invalid_identity_scalars_flags_and_clock_fail_before_statistics(self):
        row=speed_row()
        changes=[{'id':str(UUID(int=1))},{'id':'F'*64},{'id':'g'*64},
            {'speed_kmh':True},{'speed_kmh':float('nan')},{'elapsed_seconds':float('inf')},
            {'elapsed_seconds':0},{'source_track_id':True},{'created_at':'2026-11-10T12:00:00'},
            {'time_basis':'source_pts'},{'field_accepted':True},{'test_only':False}]
        for change in changes:
            with self.subTest(change=change),self.assertRaises(ValueError):
                validate_row('speed_measurements',row|change,SPEED_RAW_COLUMNS)

    def test_evidence_payload_hash_is_checked_independently_of_projection(self):
        row=speed_row();row['evidence']['limitations'].append('changed evidence')
        with self.assertRaisesRegex(ValueError,'payload hash'):
            validate_row('speed_measurements',row,SPEED_RAW_COLUMNS)

    def test_hash_consistent_nested_numeric_booleans_are_rejected(self):
        # Python considers True == 1.0: an equality binding must not accept that
        # as a valid producer numeric scalar, even when the digest is genuine.
        cases=(('elapsed_seconds',speed_row(step=Fraction(1,2))),
               ('speed_kmh',speed_row(distance=5/9)))
        for key,row in cases:
            with self.subTest(scalar=key):
                self.assertEqual(row[key],1.0)
                validate_row('speed_measurements',row,SPEED_RAW_COLUMNS)
                evidence=row['evidence'];evidence[key]=True
                payload={k:v for k,v in evidence.items() if k!='payload_sha256'}
                sha=hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
                evidence['payload_sha256']=sha;row['payload_sha256']=sha
                with self.assertRaisesRegex(ValueError,'scalar|positive|finite|binding'):
                    validate_row('speed_measurements',row,SPEED_RAW_COLUMNS)

    def test_summary_with_valid_schema_and_hash_must_match_raw_arithmetic(self):
        row=speed_row();summary=expected_summaries([row]);summary[0]['mean_kmh']=19.
        study,desc=snapshot(self.root,[row],summary)
        with self.assertRaisesRegex(SnapshotIntegrityError,'reconcile'):
            list(speed_summary_rows(SpoolReader(self.root,study,desc)))

    def test_retained_created_at_and_camera_must_stay_inside_selection(self):
        for change in ({'created_at':'2026-11-11T00:00:00+00:00'},
                       {'created_at':'2026-11-09T23:59:59+00:00'}):
            with self.subTest(change=change):
                study,desc=snapshot(self.root,[speed_row()|change])
                with self.assertRaisesRegex(SnapshotIntegrityError,'outside snapshot selection'):
                    list(speed_summary_rows(SpoolReader(self.root,study,desc)))
        study,desc=snapshot(self.root,[speed_row()]);study['source_selection']['camera_ids']=[str(UUID(int=999))]
        # Rebind all study-selection metadata: the retained row itself must still fail.
        desc['input_sha256']=digest(study)
        rebind_manifest(self.root,desc,lambda m:m.update(input_sha256=digest(study),selection=study['source_selection']))
        with self.assertRaisesRegex(SnapshotIntegrityError,'outside snapshot selection'):
            list(speed_summary_rows(SpoolReader(self.root,study,desc)))

    def test_historical_v2_bytes_and_hash_stay_immutable(self):
        study,desc=historical_snapshot(self.root);path=self.root/desc['manifest_ref'];before=path.read_bytes()
        reader=SpoolReader(self.root,study,desc);reader.verify()
        self.assertEqual(list(speed_summary_rows(reader)),[])
        self.assertEqual(set(reader.entries),{'events','turning_events','assessments'})
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(hashlib.sha256(before).hexdigest(),desc['manifest_sha256'])

    def test_schema3_missing_speed_member_and_version_mismatch_are_corrupt(self):
        for member in ('speed_measurements','speed_summary'):
            with self.subTest(member=member):
                study,desc=snapshot(self.root)
                rebind_manifest(self.root,desc,lambda m:m.update(tables=[e for e in m['tables'] if e['name']!=member]))
                with self.assertRaisesRegex(SnapshotIntegrityError,'population missing'):
                    SpoolReader(self.root,study,desc)
        study,desc=snapshot(self.root);desc['schema_version']=2
        with self.assertRaisesRegex(SnapshotIntegrityError,'binding mismatch'):SpoolReader(self.root,study,desc)
        desc['schema_version']=99
        with self.assertRaisesRegex(SnapshotIntegrityError,'Unsupported'):SpoolReader(self.root,study,desc)

    def test_missing_appended_and_truncated_speed_member_are_rejected(self):
        for mutation in ('missing','append','truncate'):
            with self.subTest(mutation=mutation):
                study,desc=snapshot(self.root,[speed_row()]);path=(self.root/desc['manifest_ref']).parent/'speed_measurements.jsonl'
                data=path.read_bytes()
                if mutation=='missing':path.unlink()
                elif mutation=='append':path.write_bytes(data+data)
                else:path.write_bytes(data[:-1])
                with self.assertRaisesRegex(SnapshotIntegrityError,'missing|length'):
                    list(speed_summary_rows(SpoolReader(self.root,study,desc)))

    def test_duplicate_measurement_ids_cannot_be_spooled_twice(self):
        row=speed_row()
        with self.assertRaisesRegex(ValueError,'identity/order conflict'):
            snapshot(self.root,[row,deepcopy(row)])

    def test_semantically_valid_late_row_edit_requires_complete_hash_check(self):
        rows=[speed_row(track=i) for i in range(1,514)];study,desc=snapshot(self.root,rows)
        path=(self.root/desc['manifest_ref']).parent/'speed_measurements.jsonl'
        lines=path.read_bytes().splitlines(keepends=True)
        changed=lines[-1].replace(b'12:00:00+00:00',b'12:00:01+00:00')
        self.assertNotEqual(changed,lines[-1]);self.assertEqual(len(changed),len(lines[-1]))
        lines[-1]=changed;path.write_bytes(b''.join(lines))
        reader=SpoolReader(self.root,study,desc)
        prefix=reader.rows('speed_measurements');self.assertEqual(next(prefix)['id'],sorted(rows,key=lambda r:r['id'])[0]['id']);prefix.close()
        with self.assertRaisesRegex(SnapshotIntegrityError,'hash/count'):
            list(speed_summary_rows(reader))


if __name__=='__main__':unittest.main()
