"""Bounded experimental speed protocol, immutable storage, and scoped statistics."""
from copy import deepcopy
from fractions import Fraction
import hashlib
import json
import math
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy import select
from traffic_api.models import SpeedMeasurement, AnalysisSession
from study_tools.speed_timing import (derive_observation_timing, verify_observation_timing,
    validate_observation_anchor, OBSERVATION_PROJECTION_FIELDS)
from datetime import datetime


class SpeedEvidenceConflict(ValueError):
    """Retain the journal for operator review instead of replacing history."""


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def bounded_json(value,limit):
    encoded=json.dumps(value,allow_nan=False,separators=(',',':'))
    if len(encoded.encode())>limit:raise ValueError('Speed metadata exceeds limit')
    return json.loads(encoded)


def validate_source_time(value):
    if not isinstance(value,dict):raise ValueError('Source clock must be an object')
    allowed={'epoch','pts','time_base','time_base_num','time_base_den','relative_seconds','kind','observation_anchor'}
    if set(value)-allowed:raise ValueError('Unknown source clock fields')
    result=bounded_json(value,2048)
    if type(result.get('pts')) is not int or not -(2**63)<=result['pts']<2**63:raise ValueError('Invalid PTS')
    raw_base=result.get('time_base')
    if raw_base is None:
        if any(type(result.get(k)) is not int or not 0<result[k]<2**63 for k in ('time_base_num','time_base_den')):raise ValueError('Invalid rational clock')
        base=Fraction(result['time_base_num'],result['time_base_den'])
        result['time_base']=str(base)
    else:
        if not isinstance(raw_base,str) or len(raw_base)>64:raise ValueError('Invalid source time base')
        base=Fraction(raw_base)
    if base<=0 or max(base.numerator,base.denominator)>=2**63:raise ValueError('Invalid source time base')
    if 'epoch' in result and (not isinstance(result['epoch'],str) or not 1<=len(result['epoch'])<=256):raise ValueError('Invalid epoch')
    if 'time_base_num' in result or 'time_base_den' in result:
        if any(type(result.get(k)) is not int or not 0<result[k]<2**63 for k in ('time_base_num','time_base_den')):raise ValueError('Invalid rational clock')
        if Fraction(result['time_base_num'],result['time_base_den'])!=base:raise ValueError('Conflicting rational clock')
    if 'relative_seconds' in result and (type(result['relative_seconds']) not in (int,float) or not math.isfinite(result['relative_seconds']) or result['relative_seconds']<0):raise ValueError('Invalid source offset')
    if 'observation_anchor' in result:
        if not result.get('epoch'):raise ValueError('Observation anchor requires source epoch')
        result['observation_anchor']=validate_observation_anchor(result['observation_anchor'],
            epoch=result.get('epoch'),time_base=base,pts=result['pts'])
    return result


def validate_measurement(value,**context):
    try:return _validate_measurement(value,**context)
    except (TypeError,KeyError,AttributeError,IndexError,OverflowError,ZeroDivisionError,RecursionError) as error:
        raise ValueError('Malformed speed measurement') from error


def _validate_measurement(value,*,camera_id=None,session_id=None,frame_id=None,source_time=None):
    from study_tools.speed_tracker import validate_calibration,ALGORITHM
    if not isinstance(value,dict):raise ValueError('Measurement must be an object')
    row=bounded_json(value,24_576)
    required={'measurement_id','traversal_id','camera_id','session_id','source_epoch','track_id','label','direction',
              'calibration_id','calibration_version','calibration','algorithm','distance_m','elapsed_seconds','speed_kmh',
              'crossings','timing_bounds','quality','field_accepted','test_only','limitations','payload_sha256'}
    if set(row)!=required:raise ValueError('Unknown or missing measurement fields')
    for key in ('camera_id','session_id'):UUID(row[key])
    if camera_id is not None and row['camera_id']!=str(camera_id):raise ValueError('Speed camera mismatch')
    if session_id is not None and row['session_id']!=str(session_id):raise ValueError('Speed session mismatch')
    if row['field_accepted'] is not False or row['test_only'] is not True or row['algorithm']!=ALGORITHM:raise ValueError('Speed is experimental only')
    if row['quality'] not in {'experimental_estimate','experimental_unbounded_timing'}:raise ValueError('Invalid experimental quality')
    if row['label'] not in {'car','motorcycle','bus','truck'} or row['direction'] not in {'a_to_b','b_to_a'}:raise ValueError('Invalid vehicle or direction')
    suffix=row['track_id'].removeprefix(row['session_id']+':') if isinstance(row['track_id'],str) else ''
    if row['track_id']!=row['session_id']+':'+suffix or not suffix.isascii() or not suffix.isdecimal() or not 0<int(suffix)<2**63:raise ValueError('Invalid speed track identity')
    calibration=json.loads(json.dumps(validate_calibration(row['calibration'])))
    if calibration!=row['calibration'] or row['calibration_id']!=calibration['calibration_id'] or row['calibration_version']!=calibration['version']:raise ValueError('Calibration snapshot mismatch')
    for key in ('distance_m','elapsed_seconds','speed_kmh'):
        if type(row[key]) not in (int,float) or not math.isfinite(row[key]) or row[key]<=0:raise ValueError('Invalid speed scalar')
    if row['distance_m']!=calibration['distance_m'] or not math.isclose(row['speed_kmh'],3.6*row['distance_m']/row['elapsed_seconds'],rel_tol=1e-12):raise ValueError('Speed arithmetic mismatch')
    crossings=row['crossings']
    if not isinstance(crossings,list) or len(crossings)!=2 or any(not isinstance(c,dict) for c in crossings) or [c.get('gate') for c in crossings]!=row['direction'].split('_to_'):raise ValueError('Invalid crossing pair')
    instants=[];brackets=[]
    for cross in crossings:
        before,after=cross['before'],cross['after']
        for point in (cross['point'],before['point'],after['point']):
            if not isinstance(point,list) or len(point)!=2 or any(type(v) not in (int,float) or not 0<=v<=1 for v in point):raise ValueError('Invalid crossing point')
        if any(type(p['frame_id']) is not int or p['frame_id']<1 for p in (before,after)) or after['frame_id']<=before['frame_id']:raise ValueError('Invalid crossing frame order')
        if frame_id is not None and after['frame_id']>frame_id:raise ValueError('Future crossing evidence')
        values=[]
        for p in (before,after):
            clock=validate_source_time(p['source_time'])
            if clock.get('epoch')!=row['source_epoch']:raise ValueError('Crossing epoch mismatch')
            values.append(clock['pts']*Fraction(clock['time_base']))
        instant=Fraction(cross['source_seconds_rational'])
        if not values[0]<values[1] or not values[0]<=instant<=values[1] or float(values[1]-values[0])>calibration['max_gap_s']:raise ValueError('Invalid crossing interval')
        instants.append(instant)
        brackets.append(values)
    if not instants[0]<instants[1] or not math.isclose(float(instants[1]-instants[0]),row['elapsed_seconds'],rel_tol=1e-12):raise ValueError('Crossing duration mismatch')
    if row['elapsed_seconds']>calibration['max_traversal_s']:raise ValueError('Traversal timeout')
    shortest=float(brackets[1][0]-brackets[0][1]);longest=float(brackets[1][1]-brackets[0][0]);factor=3.6*row['distance_m']
    expected_bounds={'duration_min_s':max(0.,shortest),'duration_max_s':longest,'speed_min_kmh':factor/longest,
        'speed_max_kmh':factor/shortest if shortest>0 else None,'scope':'crossing_brackets_only_excludes_distance_geometry_identity_error'}
    if row['timing_bounds']!=expected_bounds or row['quality']!=('experimental_estimate' if shortest>0 else 'experimental_unbounded_timing'):raise ValueError('Invalid timing bounds or quality')
    if source_time is not None and (source_time.get('epoch')!=row['source_epoch'] or instants[-1]>source_time['pts']*Fraction(source_time['time_base'])):raise ValueError('Measurement clock mismatch')
    if row['traversal_id']!=row['measurement_id'] or len(row['measurement_id'])!=64:raise ValueError('Invalid measurement identity')
    first=crossings[0]
    identity={'camera_id':row['camera_id'],'session_id':row['session_id'],'source_epoch':row['source_epoch'],
        'track_id':row['track_id'],'section_geometry_sha256':calibration['geometry_sha256'],
        'first_gate':first['gate'],
        'first_before':{k:first['before'][k] for k in ('frame_id','source_time')},
        'first_after':{k:first['after'][k] for k in ('frame_id','source_time')}}
    if digest(identity)!=row['measurement_id']:raise ValueError('Traversal identity mismatch')
    expected=digest({k:v for k,v in row.items() if k!='payload_sha256'})
    if expected!=row['payload_sha256']:raise ValueError('Measurement digest mismatch')
    return row


def validate_speed(value,*,session_id,frame_id,source_time=None,camera_id=None):
    if not isinstance(value,dict):raise ValueError('Speed envelope must be an object')
    row=bounded_json(value,262_144)
    allowed={'status','state','test_only','field_accepted','camera_id','calibration_id','calibration_version',
        'calibration_geometry_sha256','calibration_calculation_sha256','measurements','tracks','diagnostics'}
    if set(row)-allowed:raise ValueError('Unknown speed envelope fields')
    state=row.get('status',row.get('state'))
    if state not in {'disabled','unavailable','experimental'}:raise ValueError('Invalid speed state')
    if row.get('test_only',True) is not True:raise ValueError('Speed is test only')
    if 'camera_id' in row:
        if not isinstance(row['camera_id'],str):raise ValueError('Invalid speed envelope camera')
        UUID(row['camera_id'])
        if camera_id is not None and row['camera_id']!=str(camera_id):raise ValueError('Speed envelope camera mismatch')
    if not isinstance(row.get('measurements'),list) or len(row['measurements'])>300:raise ValueError('Invalid speed measurements')
    if not isinstance(row.get('tracks'),dict) or len(row['tracks'])>300:raise ValueError('Invalid speed tracks')
    if not isinstance(row.get('diagnostics'),list) or len(row['diagnostics'])>1024 or row.get('field_accepted') is not False:raise ValueError('Invalid speed diagnostics')
    row['measurements']=[validate_measurement(r,camera_id=camera_id,session_id=session_id,frame_id=frame_id,source_time=source_time) for r in row['measurements']]
    if len({r['measurement_id'] for r in row['measurements']})!=len(row['measurements']):raise ValueError('Duplicate speed measurement')
    for track_id,track in row['tracks'].items():
        if not isinstance(track_id,str) or len(track_id)>128 or not isinstance(track,dict):raise ValueError('Invalid displayed speed track')
        prefix=str(session_id)+':'
        if not track_id.startswith(prefix) or not track_id[len(prefix):].isascii() or not track_id[len(prefix):].isdecimal():raise ValueError('Displayed speed track session mismatch')
        if set(track)-{'speed_kmh','measurement_id','quality','reason','field_accepted'}:raise ValueError('Unknown speed track fields')
        if track.get('quality') not in {'unavailable','experimental_estimate','experimental_unbounded_timing'}:raise ValueError('Invalid displayed speed quality')
        if not isinstance(track.get('reason'),str) or len(track['reason'])>256:raise ValueError('Invalid speed reason')
        identity=track.get('measurement_id')
        if identity is not None and (not isinstance(identity,str) or len(identity)!=64 or any(c not in '0123456789abcdef' for c in identity)):raise ValueError('Invalid displayed measurement identity')
        speed=track.get('speed_kmh')
        if speed is not None and (type(speed) not in (float,int) or not math.isfinite(speed) or speed<=0):raise ValueError('Invalid displayed speed')
        if track.get('field_accepted') is not False:raise ValueError('Invalid speed acceptance')
    if state!='experimental' and (row['measurements'] or row['tracks']):raise ValueError('Inactive speed contains results')
    for item in row['diagnostics']:
        if not isinstance(item,dict) or set(item)-{'reason','track_id'} or not isinstance(item.get('reason'),str) or len(item['reason'])>256:raise ValueError('Invalid speed diagnostic')
        if 'track_id' in item and (not isinstance(item['track_id'],str) or len(item['track_id'])>256):raise ValueError('Invalid diagnostic track')
    return row


def _frame_timing(row,event):
    clock=validate_source_time(event['source_time']) if event.get('source_time') is not None else {}
    return derive_observation_timing(row,clock.get('observation_anchor'))


def _lock_timing_session(session,event):
    owner=session.get(AnalysisSession,UUID(str(event['session_id'])),with_for_update=True)
    if owner is None or str(owner.camera_id)!=str(event['camera_id']):
        raise SpeedEvidenceConflict('Speed timing session mismatch')


def _check_anchor_consistency(session,row,timing):
    if timing is None:return
    anchor=timing['observation_timing']['observation_anchor']
    for pending in session.new:
        if (isinstance(pending,SpeedMeasurement) and str(pending.camera_id)==row['camera_id']
                and str(pending.session_id)==row['session_id'] and pending.source_epoch==row['source_epoch']
                and pending.observation_timing is not None
                and pending.observation_timing.get('observation_anchor')!=anchor):
            raise SpeedEvidenceConflict('Immutable source observation anchor conflict')
    retained=session.scalar(select(SpeedMeasurement.observation_timing).where(
        SpeedMeasurement.camera_id==UUID(row['camera_id']),
        SpeedMeasurement.session_id==UUID(row['session_id']),
        SpeedMeasurement.source_epoch==row['source_epoch'],
        SpeedMeasurement.observed_at.is_not(None)).limit(1))
    if retained is not None and retained.get('observation_anchor')!=anchor:
        raise SpeedEvidenceConflict('Immutable source observation anchor conflict')


def _check_timing_retry(previous,row,timing):
    try:
        stored=verify_observation_timing(previous.evidence,previous.observed_at,
            previous.observation_timing,previous.observation_timing_sha256)
    except ValueError:
        raise SpeedEvidenceConflict('Retained observation timing invalid') from None
    if previous.payload_sha256!=row['payload_sha256'] or stored!=timing:
        raise SpeedEvidenceConflict('Immutable speed measurement conflict (payload or timing)')


def apply_speed_frame(session,event):
    if (event.get('speed') or {}).get('measurements'):_lock_timing_session(session,event)
    for row in (event.get('speed') or {}).get('measurements',[]):
        row=validate_measurement(row,camera_id=event['camera_id'],session_id=event['session_id'],frame_id=event['frame_id'],source_time=event.get('source_time'))
        timing=_frame_timing(row,event)
        _check_anchor_consistency(session,row,timing)
        previous=session.get(SpeedMeasurement,row['measurement_id'])
        if previous is not None:
            _check_timing_retry(previous,row,timing)
            continue
        projection=dict.fromkeys(OBSERVATION_PROJECTION_FIELDS)
        if timing is not None:
            projection.update(timing)
            projection['observed_at']=datetime.fromisoformat(timing['observed_at'].replace('Z','+00:00'))
        session.add(SpeedMeasurement(id=row['measurement_id'],camera_id=UUID(row['camera_id']),session_id=UUID(row['session_id']),
            source_track_id=int(row['track_id'].rsplit(':',1)[-1]),source_epoch=row['source_epoch'],
            calibration_id=row['calibration_id'],calculation_sha256=row['calibration']['calculation_sha256'],
            direction=row['direction'],observed_label=row['label'],speed_kmh=row['speed_kmh'],
            elapsed_seconds=row['elapsed_seconds'],payload_sha256=row['payload_sha256'],evidence=row,**projection))


def verify_speed_retry(session,event):
    """A committed frame may be retried, but its immutable evidence cannot change."""
    if (event.get('speed') or {}).get('measurements'):_lock_timing_session(session,event)
    for row in (event.get('speed') or {}).get('measurements',[]):
        row=validate_measurement(row,camera_id=event['camera_id'],session_id=event['session_id'],frame_id=event['frame_id'],source_time=event.get('source_time'))
        previous=session.get(SpeedMeasurement,row['measurement_id'])
        if previous is None:
            raise SpeedEvidenceConflict('Immutable speed measurement conflict on frame retry')
        timing=_frame_timing(row,event)
        _check_anchor_consistency(session,row,timing)
        _check_timing_retry(previous,row,timing)


def summary(rows):
    return summary_values([row.speed_kmh for row in rows])


def summary_values(values):
    values=sorted(values)
    n=len(values);p=(n-1)*.85
    return {'sample_count':n,'mean_kmh':sum(values)/n if n else None,
            'p85_kmh':values[math.floor(p)]+(values[math.ceil(p)]-values[math.floor(p)])*(p-math.floor(p)) if n else None,
            'percentile_method':'linear (n-1)*0.85','field_accepted':False,'test_only':True,
            'speed_type':'section_average','sample_unit':'completed_vehicle_traversal'}


def create_live_speed_router(session_factory):
    router=APIRouter(tags=['experimental speed'])
    @router.get('/api/cameras/{camera_id}/speed-measurements')
    def get_speed(camera_id:UUID,response:Response,session_id:UUID,calculation_sha256:str=Query(min_length=64,max_length=64),
                  direction:str|None=Query(default=None,pattern='^(a_to_b|b_to_a)$'),summary_only:bool=False):
        response.headers['Cache-Control']='no-store'
        query=select(SpeedMeasurement).where(SpeedMeasurement.camera_id==camera_id,SpeedMeasurement.session_id==session_id,
            SpeedMeasurement.calculation_sha256==calculation_sha256)
        if direction:query=query.where(SpeedMeasurement.direction==direction)
        # Bounded diagnostic endpoint, never silently truncate a survey statistic.
        if summary_only:
            # Do not fetch JSON crossing evidence for a five-second status poll.
            query=query.with_only_columns(SpeedMeasurement.speed_kmh)
        with session_factory() as db:rows=db.scalars(query.order_by(SpeedMeasurement.id).limit(10001)).all()
        if len(rows)>10000:raise HTTPException(422,'Scope exceeds diagnostic limit; select a smaller session')
        return {'summary':summary_values(rows) if summary_only else summary(rows),
                'measurements':[] if summary_only else [deepcopy(r.evidence) for r in rows],
                'scope':{'camera_id':str(camera_id),'session_id':str(session_id),'calculation_sha256':calculation_sha256,'direction':direction}}
    return router
