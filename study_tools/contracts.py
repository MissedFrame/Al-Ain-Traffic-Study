"""Bounded version-one draft study contract; assertions are not authenticated approvals."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_BYTES = 4 * 1024 * 1024
MAX_ROWS = 10000
CLASSES = ('LV', 'MV', 'HV', 'MC', 'CAR', 'VAN', 'BUS', 'RIGID2', 'RIGID3', 'ARTIC3PLUS', 'OTHER')
FIELDS = {'schema_version','study_id','revision','name','site','timezone','data_kind',
          'protocol','permissions','references','predictions','recording_segments',
          'calibrations','speed_samples','survey','readiness_request','source_selection'}


def canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                          allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise ValueError('Expected finite bounded JSON metadata') from exc


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def text(value, name, *, nullable=False, limit=240):
    if nullable and value is None:
        return value
    if type(value) is not str or not value.strip() or len(value) > limit or any(ord(c)<32 for c in value):
        raise ValueError(f'{name} must be a nonempty bounded printable string')
    return value


def aware(value, name='timestamp', *, nullable=False):
    if nullable and value is None:
        return None
    text(value,name,limit=80)
    try:
        parsed = datetime.fromisoformat(value.replace('Z','+00:00'))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError('Naive timestamp')
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f'{name} requires an aware ISO-8601 timestamp') from exc


def fields(value, expected, name):
    if type(value) is not dict or set(value)!=set(expected):
        raise ValueError(f'{name} fields do not match schema version 1')


def approval(value):
    text(value['approved_by'],'approved_by',nullable=True)
    aware(value['approved_at'],'approved_at',nullable=True)
    if (value['approved_by'] is None)!=(value['approved_at'] is None):
        raise ValueError('Approval identity and aware time must both be supplied or absent')


def finite_number(value,name,minimum=0,maximum=None,nullable=False):
    if nullable and value is None:return
    if type(value) not in (int,float) or not minimum<=value or (maximum is not None and value>maximum):
        raise ValueError(f'{name} requires a finite number in range')
    # canonical rejects NaN/Infinity; enforce locally as well.
    import math
    if not math.isfinite(value):raise ValueError(f'{name} requires a finite number')


def new_study(name, site, timezone='Asia/Dubai', study_id=None):
    result = {'schema_version':1,'study_id':study_id or str(uuid4()),'revision':1,
        'name':name,'site':site,'timezone':timezone,'data_kind':'real',
        'protocol':{'version':'draft-v1','approved_by':None,'approved_at':None,
                    'time_tolerance_seconds':None,'thresholds':None},
        'permissions':[],'references':[],'predictions':[],'recording_segments':[],
        'calibrations':[],'speed_samples':[],
        'survey':{'start':None,'end':None,'approved_by':None,'approved_at':None,'required_hours':72},
        'source_selection':{'camera_ids':[],'start':None,'end':None},
        'readiness_request':'config/validation/release-request.example.json'}
    return validate_study(result)


def validate_study(document):
    if len(canonical(document))>MAX_BYTES:raise ValueError('Study exceeds 4 MiB bound')
    version=document.get('schema_version') if type(document) is dict else None
    if type(version) is not int or version not in (1,2,3):raise ValueError('Unsupported study version')
    fields(document,FIELDS|({'day_comparison'} if version in (2,3) else set())|
           ({'prototype_profile','narrative'} if version==3 else set()),'Study')
    if version in (2,3):
        from .day_comparison import validate_policy
        validate_policy(document['day_comparison'])
    if version==3:
        from .prototype_reports import validate_prototype_fields
        validate_prototype_fields(document)
    try:
        if str(UUID(document['study_id']))!=document['study_id']:raise ValueError('Noncanonical UUID')
    except (ValueError,TypeError,AttributeError) as exc:raise ValueError('study_id must be canonical UUID') from exc
    if type(document['revision']) is not int or document['revision']<1:raise ValueError('revision must be positive integer')
    for name in ('name','site'):text(document[name],name)
    try:ZoneInfo(document['timezone'])
    except (ZoneInfoNotFoundError,TypeError,ValueError) as exc:raise ValueError('timezone must be IANA zone') from exc
    if document['data_kind'] not in ('synthetic','real'):raise ValueError('Invalid data_kind')
    p=document['protocol']
    fields(p,{'version','approved_by','approved_at','time_tolerance_seconds','thresholds'},'Protocol')
    text(p['version'],'protocol version');approval(p)
    finite_number(p['time_tolerance_seconds'],'time tolerance',maximum=3600,nullable=True)
    if p['thresholds'] is not None:
        fields(p['thresholds'],{'min_recall','min_precision','min_route_accuracy','min_class_accuracy'},'Thresholds')
        for key,value in p['thresholds'].items():finite_number(value,key,maximum=1,nullable=True)
    survey=document['survey']
    fields(survey,{'start','end','approved_by','approved_at','required_hours'},'Survey');approval(survey)
    start=aware(survey['start'],'survey start',nullable=True);end=aware(survey['end'],'survey end',nullable=True)
    if (start is None)!=(end is None) or start is not None and end<=start:raise ValueError('Survey interval requires ordered start/end')
    if type(survey['required_hours']) is not int or survey['required_hours']!=72:raise ValueError('Original study requires 72 hours')
    selection=document['source_selection'];fields(selection,{'camera_ids','start','end'},'Source selection')
    if type(selection['camera_ids']) is not list or len(selection['camera_ids'])>100:raise ValueError('Bounded camera UUID list required')
    if len(set(selection['camera_ids']))!=len(selection['camera_ids']):raise ValueError('Duplicate source camera')
    for camera_id in selection['camera_ids']:
        try:
            if str(UUID(camera_id))!=camera_id:raise ValueError('Noncanonical camera UUID')
        except (ValueError,TypeError,AttributeError) as exc:raise ValueError('Source camera must be canonical UUID') from exc
    selection_start=aware(selection['start'],'selection start',nullable=True)
    selection_end=aware(selection['end'],'selection end',nullable=True)
    if (selection_start is None)!=(selection_end is None) or selection_start is not None and selection_end<=selection_start:
        raise ValueError('Selection interval requires ordered start/end')
    if document['readiness_request'] is not None:
        from dataset_tools.paths import _validate_relative_path
        _validate_relative_path(document['readiness_request'])
    for name in ('permissions','references','predictions','recording_segments','calibrations','speed_samples'):
        rows=document[name]
        if type(rows) is not list or len(rows)>MAX_ROWS:raise ValueError(f'{name} exceeds bounded array contract')
        ids=set()
        for row in rows:
            if type(row) is not dict:raise ValueError(f'{name} requires object rows')
            text(row.get('id'),f'{name} id',limit=160)
            if row['id'] in ids:raise ValueError(f'Duplicate {name} id')
            ids.add(row['id'])
    for permission in document['permissions']:
        fields(permission,{'id','scope','approved_by','approved_at','evidence_ref'},'Permission')
        approval(permission);text(permission['scope'],'permission scope');text(permission['evidence_ref'],'evidence reference',nullable=True)
    for name in ('references','predictions'):
        for row in document[name]:
            expected={'id','occurred_at','session_id','route','study_class'}|({'status','reason'} if name=='references' else {'reference_id'})
            fields(row,expected,name);aware(row['occurred_at']);text(row['session_id'],'session_id',limit=160)
            text(row['route'],'route',nullable=True,limit=120)
            if row['study_class'] is not None and row['study_class'] not in CLASSES:raise ValueError('Study classes cannot be inferred from generic labels')
            if name=='references':
                if row['status'] not in ('certain','unresolved','excluded'):raise ValueError('Invalid reference status')
                text(row['reason'],'reference reason',nullable=True)
                if row['status']!='certain' and row['reason'] is None:raise ValueError('Unresolved/excluded reference requires reason')
            else:text(row['reference_id'],'reference_id',nullable=True,limit=160)
    # Detailed retained-media and calibration contracts are owned by the backend.
    return copy.deepcopy(document)
