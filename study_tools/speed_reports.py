"""Retained experimental speed evidence and disk-backed exact report populations."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
import math
import re
import sqlite3
from uuid import UUID

from .contracts import aware
from .speed_tracker import ALGORITHM, validate_calibration
from .speed_timing import OBSERVATION_PROJECTION_FIELDS, verify_observation_timing

SPEED_TIME_BASIS = 'database_created_at_ingestion_time'
SPEED_GROUP_COLUMNS = ['camera_id','session_id','calculation_sha256','direction']
SPEED_RAW_COLUMNS = ['id','created_at','camera_id','session_id','source_track_id',
    'source_epoch','calibration_id','calculation_sha256','direction','observed_label',
    'speed_kmh','elapsed_seconds','payload_sha256','evidence','time_basis','test_only','field_accepted']
SPEED_SUMMARY_COLUMNS = [*SPEED_GROUP_COLUMNS,'time_basis','sample_count','mean_kmh','p85_kmh',
    'percentile_convention','speed_type','sample_unit','test_only','field_accepted']
PERCENTILE_CONVENTION = 'linear_interpolation_(n-1)*0.85'
OBSERVATION_SPEED_TIME_BASIS = 'declared_source_pts_completion_observation_time'
UNKNOWN_SPEED_TIME_BASIS = 'observation_time_unknown'
OBSERVATION_SPEED_RAW_COLUMNS = [*SPEED_RAW_COLUMNS,*OBSERVATION_PROJECTION_FIELDS]
SPEED_TIMING_DIAGNOSTIC_COLUMNS = [*OBSERVATION_SPEED_RAW_COLUMNS,'timing_reason']
UNKNOWN_TIMING_REASON = 'observation_mapping_not_retained'


def speed_time_basis(schema_version):
    if type(schema_version) is not int or schema_version not in (2,3,4):
        raise ValueError('Unsupported speed snapshot version')
    return OBSERVATION_SPEED_TIME_BASIS if schema_version==4 else SPEED_TIME_BASIS


def speed_timing_diagnostic_scope(selection):
    return {'time_basis':SPEED_TIME_BASIS,'camera_ids':list(selection['camera_ids']),
        'start':selection['start'],'end':selection['end'],'session_scope':'all_retained_sessions',
        'timing_state':'all_null','outside_scope':'not_counted','not_observation_denominator':True}


def timing_report_metadata(snapshot,diagnostic_count=None):
    """Additive schema4 status only; no diagnostic count is an observation N."""
    if snapshot.get('schema_version')!=4:return {}
    if diagnostic_count is not None and (type(diagnostic_count) is not int or diagnostic_count<0):
        raise ValueError('Invalid retained timing diagnostic count')
    return {'selected_instant':'section_traversal_completion','timing_precision':'utc_microsecond_half_even',
        'diagnostic_table':'speed_timing_diagnostics','diagnostic_unknown_count':diagnostic_count,
        'diagnostic_state':'unavailable' if diagnostic_count is None else 'unknown_timing_present' if diagnostic_count else 'empty',
        'diagnostic_row_time_basis':UNKNOWN_SPEED_TIME_BASIS,
        'diagnostic_scope':snapshot.get('provenance',{}).get('speed_timing_diagnostic_scope')}


def observation_projection(row):
    """One shared verifier; callers supply already validated original evidence."""
    return verify_observation_timing(row['evidence'],*(row[key] for key in OBSERVATION_PROJECTION_FIELDS))


def validate_observation_speed_row(row):
    if type(row) is not dict or set(row)!=set(OBSERVATION_SPEED_RAW_COLUMNS):
        raise ValueError('Invalid observation speed raw schema')
    if row['time_basis']!=OBSERVATION_SPEED_TIME_BASIS:
        raise ValueError('Known speed requires observation selection basis')
    legacy={key:row[key] for key in SPEED_RAW_COLUMNS};legacy['time_basis']=SPEED_TIME_BASIS
    validate_speed_row(legacy)
    result=observation_projection(row)
    if result is None:raise ValueError('Known speed requires positive retained timing')
    return result


def validate_speed_timing_diagnostic(row):
    if type(row) is not dict or set(row)!=set(SPEED_TIMING_DIAGNOSTIC_COLUMNS):
        raise ValueError('Invalid speed timing diagnostic schema')
    if row['time_basis']!=UNKNOWN_SPEED_TIME_BASIS or row['timing_reason']!=UNKNOWN_TIMING_REASON:
        raise ValueError('Unknown timing diagnostic basis/reason mismatch')
    if any(row[key] is not None for key in OBSERVATION_PROJECTION_FIELDS):
        raise ValueError('Unknown timing diagnostic must have all-null projection')
    legacy={key:row[key] for key in SPEED_RAW_COLUMNS};legacy['time_basis']=SPEED_TIME_BASIS
    validate_speed_row(legacy)
    if observation_projection(row) is not None:raise ValueError('Unknown diagnostic cannot have known timing')


def _digest(value):
    # Producer hashes use JSON's default ASCII escaping, unlike study canonical JSON.
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def _sha(value):
    if type(value) is not str or not re.fullmatch('[0-9a-f]{64}',value):
        raise ValueError('Speed identity/hash requires lowercase SHA256')


def _uuid(value):
    if type(value) is not str or str(UUID(value))!=value:
        raise ValueError('Speed camera/session requires canonical UUID')


def _positive(value):
    if type(value) not in (int,float) or not math.isfinite(value) or value<=0:
        raise ValueError('Speed scalar must be finite and positive')


def _flags(row,time_basis=SPEED_TIME_BASIS):
    if row['time_basis']!=time_basis or row['test_only'] is not True or row['field_accepted'] is not False:
        raise ValueError('Speed evidence is ingestion-selected and experimental only')


def _group(row,time_basis=SPEED_TIME_BASIS):
    for name in ('camera_id','session_id'): _uuid(row[name])
    _sha(row['calculation_sha256'])
    if row['direction'] not in ('a_to_b','b_to_a'):raise ValueError('Invalid speed direction')
    _flags(row,time_basis)


def _clock(value,epoch):
    if type(value) is not dict or set(value)-{'epoch','pts','time_base','time_base_num','time_base_den','relative_seconds','kind'}:
        raise ValueError('Invalid retained speed source clock')
    if value.get('epoch')!=epoch or type(value.get('pts')) is not int or not -(2**63)<=value['pts']<2**63:
        raise ValueError('Invalid retained speed PTS/epoch')
    raw=value.get('time_base')
    if type(raw) is not str or len(raw)>64:raise ValueError('Invalid retained speed time base')
    base=Fraction(raw)
    if base<=0 or max(base.numerator,base.denominator)>=2**63:raise ValueError('Invalid retained speed time base')
    if 'time_base_num' in value or 'time_base_den' in value:
        if any(type(value.get(key)) is not int or not 0<value[key]<2**63 for key in ('time_base_num','time_base_den')):
            raise ValueError('Invalid retained speed rational clock')
        if Fraction(value['time_base_num'],value['time_base_den'])!=base:raise ValueError('Conflicting speed time base')
    if 'relative_seconds' in value:
        offset=value['relative_seconds']
        if type(offset) not in (int,float) or not math.isfinite(offset) or offset<0:raise ValueError('Invalid retained speed source offset')
    return value['pts']*base


def validate_speed_row(row):
    """Bind stored projections to full producer evidence without importing the backend."""
    try:
        _validate_speed_row(row)
    except (KeyError,TypeError,AttributeError,IndexError,OverflowError,ZeroDivisionError,RecursionError) as error:
        raise ValueError('Malformed retained speed measurement') from error


def _validate_speed_row(row):
    if type(row) is not dict or set(row)!=set(SPEED_RAW_COLUMNS):raise ValueError('Invalid speed raw schema')
    _group(row)
    for name in ('id','payload_sha256'): _sha(row[name])
    aware(row['created_at'])
    if type(row['source_track_id']) is not int or not 0<row['source_track_id']<2**63:raise ValueError('Invalid speed source track')
    for name in ('speed_kmh','elapsed_seconds'): _positive(row[name])
    evidence=row['evidence']
    if type(evidence) is not dict or len(json.dumps(evidence,separators=(',',':'),allow_nan=False).encode())>24576:
        raise ValueError('Retained speed evidence exceeds producer bound')
    required={'measurement_id','traversal_id','camera_id','session_id','source_epoch','track_id','label','direction',
        'calibration_id','calibration_version','calibration','algorithm','distance_m','elapsed_seconds','speed_kmh',
        'crossings','timing_bounds','quality','field_accepted','test_only','limitations','payload_sha256'}
    if set(evidence)!=required:raise ValueError('Invalid retained speed evidence schema')
    # Equality alone admits True==1.0. Preserve the producer's numeric contract
    # for nested values before comparing them with the denormalized DB columns.
    for name in ('distance_m','elapsed_seconds','speed_kmh'): _positive(evidence[name])
    bindings={'id':'measurement_id','camera_id':'camera_id','session_id':'session_id','source_epoch':'source_epoch',
        'calibration_id':'calibration_id','direction':'direction','observed_label':'label','speed_kmh':'speed_kmh',
        'elapsed_seconds':'elapsed_seconds','payload_sha256':'payload_sha256','test_only':'test_only','field_accepted':'field_accepted'}
    if any(type(row[key]) is not type(evidence[source]) and key in ('test_only','field_accepted') or row[key]!=evidence[source]
           for key,source in bindings.items()):raise ValueError('Speed column/evidence binding mismatch')
    if evidence['track_id']!=row['session_id']+':'+str(row['source_track_id']):raise ValueError('Speed track binding mismatch')
    if type(row['source_epoch']) is not str or not 1<=len(row['source_epoch'])<=256:raise ValueError('Invalid speed source epoch')
    if row['observed_label'] not in ('car','motorcycle','bus','truck') or evidence['algorithm']!=ALGORITHM:
        raise ValueError('Invalid speed vehicle/algorithm')
    calibration=json.loads(json.dumps(validate_calibration(evidence['calibration'])))
    if calibration!=evidence['calibration'] or row['calibration_id']!=calibration['calibration_id'] or evidence['calibration_version']!=calibration['version']:
        raise ValueError('Speed calibration binding mismatch')
    if row['calculation_sha256']!=calibration['calculation_sha256']:raise ValueError('Speed calculation binding mismatch')
    if evidence['distance_m']!=calibration['distance_m'] or not math.isclose(row['speed_kmh'],3.6*evidence['distance_m']/row['elapsed_seconds'],rel_tol=1e-12):
        raise ValueError('Speed arithmetic mismatch')
    crossings=evidence['crossings']
    if type(crossings) is not list or len(crossings)!=2 or any(type(c) is not dict for c in crossings) or [c.get('gate') for c in crossings]!=row['direction'].split('_to_'):
        raise ValueError('Invalid retained speed crossing pair')
    instants=[];brackets=[]
    for cross in crossings:
        before,after=cross['before'],cross['after']
        for point in (cross['point'],before['point'],after['point']):
            if type(point) is not list or len(point)!=2 or any(type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=1 for v in point):
                raise ValueError('Invalid retained speed crossing point')
        if any(type(p['frame_id']) is not int or p['frame_id']<1 for p in (before,after)) or after['frame_id']<=before['frame_id']:
            raise ValueError('Invalid retained speed crossing order')
        values=[_clock(p['source_time'],row['source_epoch']) for p in (before,after)]
        instant=Fraction(cross['source_seconds_rational'])
        if not values[0]<values[1] or not values[0]<=instant<=values[1] or float(values[1]-values[0])>calibration['max_gap_s']:
            raise ValueError('Invalid retained speed crossing interval')
        instants.append(instant);brackets.append(values)
    if not instants[0]<instants[1] or not math.isclose(float(instants[1]-instants[0]),row['elapsed_seconds'],rel_tol=1e-12):
        raise ValueError('Retained speed duration mismatch')
    if row['elapsed_seconds']>calibration['max_traversal_s']:raise ValueError('Retained speed traversal timeout')
    shortest=float(brackets[1][0]-brackets[0][1]);longest=float(brackets[1][1]-brackets[0][0]);factor=3.6*evidence['distance_m']
    bounds={'duration_min_s':max(0.,shortest),'duration_max_s':longest,'speed_min_kmh':factor/longest,
        'speed_max_kmh':factor/shortest if shortest>0 else None,'scope':'crossing_brackets_only_excludes_distance_geometry_identity_error'}
    if evidence['timing_bounds']!=bounds or evidence['quality']!=('experimental_estimate' if shortest>0 else 'experimental_unbounded_timing'):
        raise ValueError('Invalid retained speed timing bounds')
    first=crossings[0]
    traversal={'camera_id':row['camera_id'],'session_id':row['session_id'],'source_epoch':row['source_epoch'],
        'track_id':evidence['track_id'],'section_geometry_sha256':calibration['geometry_sha256'],'first_gate':first['gate'],
        'first_before':{key:first['before'][key] for key in ('frame_id','source_time')},
        'first_after':{key:first['after'][key] for key in ('frame_id','source_time')}}
    if evidence['traversal_id']!=row['id'] or _digest(traversal)!=row['id']:raise ValueError('Retained speed identity mismatch')
    if _digest({key:value for key,value in evidence.items() if key!='payload_sha256'})!=row['payload_sha256']:
        raise ValueError('Retained speed payload hash mismatch')


def validate_speed_summary(row,*,time_basis=SPEED_TIME_BASIS):
    if time_basis not in (SPEED_TIME_BASIS,OBSERVATION_SPEED_TIME_BASIS):raise ValueError('Invalid speed summary basis')
    if type(row) is not dict or set(row)!=set(SPEED_SUMMARY_COLUMNS):raise ValueError('Invalid speed summary schema')
    _group(row,time_basis)
    if type(row['sample_count']) is not int or row['sample_count']<1:raise ValueError('Invalid speed summary count')
    for name in ('mean_kmh','p85_kmh'): _positive(row[name])
    if row['percentile_convention']!=PERCENTILE_CONVENTION or row['speed_type']!='section_average' or row['sample_unit']!='completed_vehicle_traversal':
        raise ValueError('Invalid speed summary convention')


class SpeedAccumulator:
    """All measurements and group keys stay in a bounded-cache SQLite scratch file."""
    def __init__(self,path,*,time_basis=SPEED_TIME_BASIS):
        if time_basis not in (SPEED_TIME_BASIS,OBSERVATION_SPEED_TIME_BASIS):raise ValueError('Invalid speed accumulator basis')
        self.time_basis=time_basis
        self.db=sqlite3.connect(path)
        self.db.execute('PRAGMA cache_size=-2048')
        self.db.execute('PRAGMA temp_store=FILE')
        self.db.execute('CREATE TABLE speed(id TEXT PRIMARY KEY,g TEXT NOT NULL,value REAL NOT NULL)')
        self.db.execute('CREATE INDEX speed_order ON speed(g,value,id)')

    def add(self,row):
        if self.time_basis==OBSERVATION_SPEED_TIME_BASIS and row.get('time_basis')!=self.time_basis:
            raise ValueError('Diagnostic/legacy rows cannot enter observation statistics')
        group=json.dumps([row[key] for key in SPEED_GROUP_COLUMNS],separators=(',',':'))
        self.db.execute('INSERT INTO speed VALUES(?,?,?)',(row['id'],group,row['speed_kmh']))

    def rows(self):
        from .spool import check_cancelled
        for group,n in self.db.execute('SELECT g,COUNT(*) FROM speed GROUP BY g ORDER BY g'):
            check_cancelled();rank=(n-1)*.85;left=math.floor(rank);right=math.ceil(rank)
            lo=hi=None
            def ordered_values():
                nonlocal lo,hi
                for index,(value,) in enumerate(self.db.execute('SELECT value FROM speed WHERE g=? ORDER BY value,id',(group,))):
                    if index%512==0:check_cancelled()
                    if index==left:lo=value
                    if index==right:hi=value
                    yield value
            # Python3.12 sum uses the incumbent compensated float summation.
            # Feeding its sorted cursor retains bounded memory and exact parity.
            total=sum(ordered_values())
            row={**dict(zip(SPEED_GROUP_COLUMNS,json.loads(group))),'time_basis':self.time_basis,
                'sample_count':n,'mean_kmh':total/n,'p85_kmh':lo+(hi-lo)*(rank-left),
                'percentile_convention':PERCENTILE_CONVENTION,'speed_type':'section_average',
                'sample_unit':'completed_vehicle_traversal','test_only':True,'field_accepted':False}
            validate_speed_summary(row,time_basis=self.time_basis);yield row

    def close(self):self.db.close()
