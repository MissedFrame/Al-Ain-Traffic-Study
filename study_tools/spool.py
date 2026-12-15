"""Immutable, bounded-memory snapshot transport. Local files are evidence, not field approval."""
from __future__ import annotations

from datetime import date, datetime, timezone
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import tempfile
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from dataset_tools.paths import _absolute_path_without_reparse, safe_file
from .contracts import canonical, digest, aware, CLASSES, MAX_BYTES
from .speed_reports import (SPEED_TIME_BASIS, SPEED_GROUP_COLUMNS, SPEED_RAW_COLUMNS,
    SPEED_SUMMARY_COLUMNS, PERCENTILE_CONVENTION, SpeedAccumulator,
    validate_speed_row, validate_speed_summary)
from .speed_reports import (OBSERVATION_SPEED_RAW_COLUMNS, SPEED_TIMING_DIAGNOSTIC_COLUMNS,
    OBSERVATION_SPEED_TIME_BASIS, validate_observation_speed_row, validate_speed_timing_diagnostic,
    speed_time_basis, speed_timing_diagnostic_scope)

CHUNK = 1024 * 1024
MAX_ROW_BYTES = 4 * CHUNK
MAX_SPOOL_BYTES = 100 * 1024**3
RESERVE_BYTES = 64 * CHUNK
MAX_TABLES = 20
_CANCEL = ContextVar('study_export_cancel',default=None)


@contextmanager
def cancellation_scope(event):
    token=_CANCEL.set(event)
    try:yield
    finally:_CANCEL.reset(token)


def check_cancelled():
    event=_CANCEL.get()
    if event is not None and event.is_set():raise InterruptedError('Package job interrupted before publication')
BASE_RAW_COLUMNS = {
 'events': ['id','occurred_at','session_id','camera_id','track_id','line_id','source_track_id','direction','line_version','line_config_sha256','observed_label','route','study_class','reference_id','context_sha256'],
 'turning_events': ['id','occurred_at','exited_at','session_id','camera_id','track_id','configuration_id','source_track_id','route','from_approach','to_approach','turn','observed_label','study_class','reference_id','config_sha256'],
 'assessments': ['id','session_id','camera_id','source_track_id','assessment_status','study_class','payload_sha256','completed_at','bundle_id','taxonomy_version'],
}
RAW_COLUMNS = {**BASE_RAW_COLUMNS, 'speed_measurements':SPEED_RAW_COLUMNS}
ANCILLARY = {'sites','cameras','counting_lines','turning_configurations','models','sessions',
             'passage_coverage_buckets','turning_coverage_buckets','turning_analysis','speed_summary'}
TABLES = set(RAW_COLUMNS) | ANCILLARY
OBSERVATION_RAW_COLUMNS = {**BASE_RAW_COLUMNS,'speed_measurements':OBSERVATION_SPEED_RAW_COLUMNS,
                          'speed_timing_diagnostics':SPEED_TIMING_DIAGNOSTIC_COLUMNS}
SOURCE_COLUMNS = ['camera_id','line_id','line_version','line_config_sha256','context_sha256','direction']
VOLUME_COLUMNS = ['interval_minutes','source_index','source_group',*SOURCE_COLUMNS,'bucket_start_local','observed_passages','coverage','timezone']
SOURCE_MAP_COLUMNS = ['source_index','source_group',*SOURCE_COLUMNS]


class SnapshotIntegrityError(ValueError):
    """Saved immutable evidence no longer matches its binding; refresh/reconcile."""


def identity(value):
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError('Snapshot identity requires canonical UUID')
    return value


def normalized(value):
    if isinstance(value, UUID): return str(value)
    if isinstance(value, datetime): return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date): return value.isoformat()
    if isinstance(value, dict): return {key: normalized(item) for key,item in value.items()}
    if isinstance(value, (tuple,list)): return [normalized(item) for item in value]
    return value


def file_hash(path):
    result=hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda:handle.read(CHUNK), b''):
            check_cancelled();result.update(chunk)
    return result.hexdigest()


def disk_preflight(path, required=0):
    check_cancelled()
    if required < 0 or shutil.disk_usage(path).free < required + RESERVE_BYTES:
        raise OSError('Insufficient local storage for complete evidence')


def durable_json(path,value,limit=MAX_BYTES):
    data=canonical(value)
    if len(data)>limit: raise ValueError('Snapshot/package metadata exceeds explicit bound')
    with Path(path).open('xb') as handle:
        handle.write(data);handle.flush();os.fsync(handle.fileno())


def raw_columns_for_version(version):
    if type(version) is not int or version not in (2,3,4,5):raise ValueError('Unsupported snapshot schema version')
    if version==5:
        from .prototype_reports import OPERATOR_REVIEW_COLUMNS, REVIEW_SELECTION_COLUMNS
        return {**BASE_RAW_COLUMNS,'operator_reviews':OPERATOR_REVIEW_COLUMNS,'review_selections':REVIEW_SELECTION_COLUMNS}
    return OBSERVATION_RAW_COLUMNS if version==4 else RAW_COLUMNS if version==3 else BASE_RAW_COLUMNS


def _validate_timing_provenance(provenance,selection):
    start,end=aware(selection['start']),aware(selection['end'])
    if not selection['camera_ids'] or end<=start or (end-start).total_seconds()>31*86400:
        raise ValueError('Observation/diagnostic snapshot requires bounded cameras and time selection')
    if (provenance.get('speed_time_basis')!=OBSERVATION_SPEED_TIME_BASIS
            or provenance.get('speed_selected_instant')!='section_traversal_completion'
            or provenance.get('speed_timing_precision')!='utc_microsecond_half_even'
            or provenance.get('speed_timing_diagnostic_scope')!=speed_timing_diagnostic_scope(selection)):
        raise ValueError('Observation snapshot timing/diagnostic provenance mismatch')


def validate_row(name,row,columns,*,schema_version=None):
    if type(row) is not dict or set(row)!=set(columns):
        raise ValueError('Snapshot row does not match declared columns')
    if name in ('operator_reviews','review_selections'):
        if schema_version!=5:raise ValueError('Operator review evidence requires snapshot5')
        from .prototype_reports import validate_operator_review_row, validate_review_selection_row
        (validate_operator_review_row if name=='operator_reviews' else validate_review_selection_row)(row)
        return
    if name=='speed_measurements':
        if schema_version==4:
            result=validate_observation_speed_row(row)
            if row['observed_at']!=result['observed_at']:raise ValueError('Observation wire timestamp must be canonical UTC microseconds')
        elif schema_version in (None,3):validate_speed_row(row)
        else:raise ValueError('Speed evidence requires snapshot schema3 or4')
        return
    if name=='speed_timing_diagnostics':
        if schema_version!=4:raise ValueError('Timing diagnostics require snapshot schema4')
        validate_speed_timing_diagnostic(row);return
    if name=='speed_summary':
        if schema_version==2:raise ValueError('Speed summary requires snapshot schema3 or4')
        validate_speed_summary(row,time_basis=speed_time_basis(schema_version or 3));return
    if name in RAW_COLUMNS:
        identity(row['id'])
        for key in ('session_id','camera_id'): identity(row[key])
        if type(row['source_track_id']) is not int or row['source_track_id']<1:
            raise ValueError('Snapshot source track requires positive integer')
        for key in ('payload_sha256',) if name=='assessments' else (('context_sha256',) if name=='events' else ('config_sha256',)):
            if type(row[key]) is not str or not re.fullmatch('[0-9a-f]{64}',row[key]):raise ValueError('Snapshot source hash is malformed')
        if row['study_class'] is not None and row['study_class'] not in CLASSES:
            raise ValueError('Snapshot study_class must be accepted study code or null')
        if name!='assessments':
            identity(row['track_id']);aware(row['occurred_at'])
            if type(row['observed_label']) is not str or not 0<len(row['observed_label'])<=24:raise ValueError('Snapshot label exceeds schema bound')
            if row['reference_id'] is not None:raise ValueError('Raw source cannot claim a manual reference identity')
            if name=='events':
                identity(row['line_id'])
                if row['direction'] not in ('negative_to_positive','positive_to_negative') or type(row['line_version']) is not int or row['line_version']<1:
                    raise ValueError('Passage configuration/direction violates schema')
                if type(row['line_config_sha256']) is not str or not re.fullmatch('[0-9a-f]{64}',row['line_config_sha256']):raise ValueError('Passage line hash is malformed')
                if row['route'] is not None:raise ValueError('Passage route must remain null')
            else:
                identity(row['configuration_id'])
                if aware(row['exited_at'])<=aware(row['occurred_at']):raise ValueError('Turning timestamps must increase')
                if row['from_approach'] not in ('north','east','south','west') or row['to_approach'] not in ('north','east','south','west') or row['turn'] not in ('left','through','right'):
                    raise ValueError('Turning route labels violate schema')
                if row['route']!=f"{row['from_approach']}:{row['turn']}:{row['to_approach']}":raise ValueError('Turning route binding mismatch')
        else:
            aware(row['completed_at'])
            if row['assessment_status'] not in ('pending','classified','unknown','review_required','not_applicable','error'):
                raise ValueError('Assessment status violates schema')
            if (row['assessment_status']=='classified') != (row['study_class'] is not None):raise ValueError('Assessment class/status mismatch')


class SpoolWriter:
    def __init__(self,root,study,*,schema_version=None):
        if schema_version is not None:raw_columns_for_version(schema_version)
        self.schema_version=schema_version
        self.root=_absolute_path_without_reparse(Path(root));self.study=study
        self.snapshot_id=str(uuid4());self.entries=[];self.total=0
        parent=self.root/'data'/'studies'/identity(study['study_id'])/'snapshots'
        # Check each existing parent before creating its child (no junction traversal).
        current=self.root
        for part in parent.relative_to(self.root).parts:
            current=current/part;current.mkdir(exist_ok=True);_absolute_path_without_reparse(current)
        disk_preflight(parent)
        self.path=parent/('.'+self.snapshot_id+'.partial');self.path.mkdir()
        self.destination=parent/self.snapshot_id

    def write(self,name,columns,rows,order):
        version=self.schema_version or 3
        allowed=set(raw_columns_for_version(version))|ANCILLARY
        if version==2:allowed.discard('speed_summary')
        if version==5:allowed.discard('speed_summary')
        if name not in allowed or name in {row['name'] for row in self.entries}:
            raise ValueError('Unexpected/duplicate snapshot table')
        if not columns or len(set(columns))!=len(columns) or not set(order)<=set(columns):
            raise ValueError('Invalid snapshot table columns/order')
        count=0;size=0;hashed=hashlib.sha256();previous=None
        with (self.path/(name+'.jsonl')).open('xb') as handle:
            for value in rows:
                row=normalized(dict(value))
                if version==4 and name=='speed_measurements':
                    # PG-aware datetime/offset spellings normalize to one wire
                    # projection, without changing timing JSON or its hash.
                    row['observed_at']=validate_observation_speed_row(row)['observed_at']
                validate_row(name,row,columns,schema_version=version)
                key=tuple(row[column] for column in order)
                if previous is not None and key<=previous: raise ValueError('Snapshot row identity/order conflict')
                previous=key;data=canonical(row)+b'\n'
                if len(data)>MAX_ROW_BYTES: raise ValueError('Snapshot row exceeds 4 MiB bound')
                self.total+=len(data)
                if self.total>MAX_SPOOL_BYTES: raise ValueError('Snapshot exceeds explicit 100 GiB disk bound')
                if count%512==0: disk_preflight(self.path)
                handle.write(data);hashed.update(data);size+=len(data);count+=1
            handle.flush();os.fsync(handle.fileno())
        entry={'name':name,'columns':columns,'rows':count,'bytes':size,'sha256':hashed.hexdigest(),'order':order}
        self.entries.append(entry);return entry

    def publish(self,provenance,peaks):
        names={row['name'] for row in self.entries}
        speed=bool(names & {'speed_measurements','speed_summary'})
        version=self.schema_version or (3 if speed else 2)
        raw=raw_columns_for_version(version)
        required=set(raw)|({'speed_summary'} if version in (3,4) else set())
        if version==5:
            from .prototype_reports import PROTOTYPE_SNAPSHOT_TABLES, validate_snapshot_provenance
            required=set(PROTOTYPE_SNAPSHOT_TABLES)
            if names!=required:raise ValueError('Prototype snapshot table inventory mismatch')
            validate_snapshot_provenance(self.study,provenance)
        if not required<=names:raise ValueError('Snapshot required population missing')
        if version==4:_validate_timing_provenance(provenance,self.study['source_selection'])
        counts={name:next(row['rows'] for row in self.entries if row['name']==name) for name in raw}
        manifest={'schema_version':version,'storage':'jsonl_spool','snapshot_id':self.snapshot_id,
            'study_id':self.study['study_id'],'revision':self.study['revision'],'input_sha256':digest(self.study),
            'selection':self.study['source_selection'],'timezone':self.study['timezone'],
            'created_at':datetime.now(timezone.utc).isoformat(),'tables':self.entries,
            'counts':counts,'provenance':provenance,'peaks':peaks,
            'technical_bounds':{'selection_days':31,'configuration_days':100,'spool_bytes':MAX_SPOOL_BYTES,'row_bytes':MAX_ROW_BYTES,'configuration_model_json_bytes':65536},
            'field_acceptance':False}
        durable_json(self.path/'manifest.json',manifest)
        sha=file_hash(self.path/'manifest.json')
        if self.destination.exists(): raise FileExistsError('Snapshot identity already exists')
        check_cancelled()
        os.rename(self.path,self.destination)
        return {'schema_version':version,'storage':'jsonl_spool','snapshot_id':self.snapshot_id,
            'study_id':self.study['study_id'],'revision':self.study['revision'],'input_sha256':digest(self.study),
            'manifest_ref':(self.destination/'manifest.json').relative_to(self.root).as_posix(),
            'manifest_sha256':sha,'counts':counts,'provenance':{**provenance,'snapshot_sha256':sha},'peaks':peaks}

    def abort(self):
        if self.path.exists(): shutil.rmtree(self.path)


class SpoolReader:
    def __init__(self,root,study,descriptor):
        try:self._load(root,study,descriptor)
        except (ValueError,KeyError,TypeError,FileNotFoundError) as error:
            message=str(error) if isinstance(error,ValueError) else 'Snapshot descriptor/member is missing or malformed'
            raise SnapshotIntegrityError(message) from None

    def _load(self,root,study,descriptor):
        if root is None: raise ValueError('Trusted project root is required for a snapshot descriptor')
        self.root=_absolute_path_without_reparse(Path(root));self.descriptor=descriptor
        sid=identity(descriptor['snapshot_id']);study_id=identity(study['study_id'])
        expected=f'data/studies/{study_id}/snapshots/{sid}/manifest.json'
        if descriptor.get('manifest_ref')!=expected: raise ValueError('Snapshot manifest path binding failed')
        version=descriptor.get('schema_version')
        raw=raw_columns_for_version(version)
        for key,value in [('storage','jsonl_spool'),('study_id',study_id),('revision',study['revision']),('input_sha256',digest(study))]:
            if descriptor.get(key)!=value: raise ValueError('Snapshot study/revision/input binding failed')
        path=safe_file(self.root,expected)
        if path.stat().st_size>MAX_BYTES: raise ValueError('Snapshot manifest exceeds metadata bound')
        data=path.read_bytes()
        if hashlib.sha256(data).hexdigest()!=descriptor['manifest_sha256']: raise ValueError('Snapshot manifest hash mismatch')
        self.manifest=json.loads(data);self.directory=path.parent
        for key in ('schema_version','storage','snapshot_id','study_id','revision','input_sha256','counts','peaks'):
            if self.manifest.get(key)!=descriptor.get(key): raise ValueError('Snapshot manifest binding mismatch')
        if self.manifest.get('selection')!=study['source_selection'] or self.manifest.get('timezone')!=study['timezone']:
            raise ValueError('Snapshot selection/timezone binding mismatch')
        if {**self.manifest.get('provenance',{}),'snapshot_sha256':descriptor['manifest_sha256']} != descriptor.get('provenance'):
            raise ValueError('Snapshot provenance binding mismatch')
        if version==4:_validate_timing_provenance(self.manifest['provenance'],self.manifest['selection'])
        if version==5:
            from .prototype_reports import validate_snapshot_provenance
            validate_snapshot_provenance(study,self.manifest['provenance'])
        entries=self.manifest.get('tables')
        if type(entries) is not list or len(entries)>MAX_TABLES: raise ValueError('Snapshot table inventory exceeds bound')
        self.entries={}
        for entry in entries:
            name=entry['name']
            if name not in set(raw)|ANCILLARY or name in self.entries: raise ValueError('Snapshot table inventory conflict')
            if name in raw and entry['columns']!=raw[name]: raise ValueError('Snapshot raw column schema mismatch')
            if name=='speed_summary' and entry['columns']!=SPEED_SUMMARY_COLUMNS:raise ValueError('Snapshot speed summary schema mismatch')
            if name in ('speed_measurements','speed_summary','speed_timing_diagnostics'):
                if version not in (3,4) or name=='speed_timing_diagnostics' and version!=4:raise ValueError('Speed evidence requires matching snapshot version')
                if entry['order']!=(SPEED_GROUP_COLUMNS if name=='speed_summary' else ['id']):raise ValueError('Snapshot speed ordering schema mismatch')
            if not entry['order'] or not set(entry['order'])<=set(entry['columns']): raise ValueError('Snapshot ordering schema mismatch')
            if type(entry['rows']) is not int or entry['rows']<0 or type(entry['bytes']) is not int or entry['bytes']<0: raise ValueError('Invalid snapshot table counts')
            self.entries[name]=entry
        required=set(raw)|({'speed_summary'} if version in (3,4) else set())
        if version==5:
            from .prototype_reports import PROTOTYPE_SNAPSHOT_TABLES
            required=set(PROTOTYPE_SNAPSHOT_TABLES)
            if set(self.entries)!=required:raise ValueError('Prototype snapshot table inventory mismatch')
        if not required<=set(self.entries): raise ValueError('Snapshot raw population missing')
        if type(descriptor.get('counts')) is not dict or set(descriptor['counts'])!=set(raw):raise ValueError('Snapshot count inventory mismatch')
        for name in raw:
            if type(descriptor['counts'][name]) is not int or descriptor['counts'][name]<0:raise ValueError('Invalid snapshot population count')
            if self.entries[name]['rows']!=descriptor['counts'][name]: raise ValueError('Snapshot population count mismatch')

    def rows(self,name):
        try:yield from self._rows(name)
        except (ValueError,KeyError,TypeError,FileNotFoundError) as error:
            message=str(error) if isinstance(error,ValueError) else 'Snapshot descriptor/member is missing or malformed'
            raise SnapshotIntegrityError(message) from None

    def _rows(self,name):
        entry=self.entries[name];path=safe_file(self.directory,name+'.jsonl')
        hashed=hashlib.sha256();count=0;size=0;previous=None
        if path.stat().st_size!=entry['bytes']: raise ValueError('Snapshot member length mismatch')
        with path.open('rb') as handle:
            while True:
                data=handle.readline(MAX_ROW_BYTES+1)
                if not data: break
                if len(data)>MAX_ROW_BYTES or not data.endswith(b'\n'): raise ValueError('Snapshot member has oversized/partial row')
                hashed.update(data);size+=len(data);count+=1
                if count%512==0:check_cancelled()
                row=json.loads(data);validate_row(name,row,entry['columns'],schema_version=self.descriptor['schema_version'])
                if canonical(row)+b'\n'!=data: raise ValueError('Snapshot member is not canonical finite JSONL')
                key=tuple(row[column] for column in entry['order'])
                if previous is not None and key<=previous: raise ValueError('Snapshot row identity/order conflict')
                previous=key;yield row
        if size!=entry['bytes'] or count!=entry['rows'] or hashed.hexdigest()!=entry['sha256']:
            raise ValueError('Snapshot member hash/count mismatch')

    def verify(self):
        for name in self.entries:
            for _ in self.rows(name): pass


def speed_summary_rows(reader):
    """Yield complete exact populations after validating retained raw/summary parity.

    The iterator must be exhausted before a report is published. Historical schema2
    has no captured speed population; callers determine that status from its version.
    """
    from itertools import zip_longest
    if reader.descriptor['schema_version']==2:return
    with tempfile.TemporaryDirectory(prefix='study-speed-') as temporary:
        disk_preflight(temporary)
        version=reader.descriptor['schema_version']
        accumulator=SpeedAccumulator(Path(temporary)/'speed.sqlite',time_basis=speed_time_basis(version))
        try:
            for index,row in enumerate(reader.rows('speed_measurements')):
                if index%512==0:disk_preflight(temporary)
                # Selection is evidence too: a retained row cannot escape the bound scope.
                selection=reader.manifest['selection'];stamp=aware(row['observed_at'] if version==4 else row['created_at'])
                if row['camera_id'] not in selection['camera_ids'] or not aware(selection['start'])<=stamp<aware(selection['end']):
                    raise SnapshotIntegrityError('Retained speed row lies outside snapshot selection')
                accumulator.add(row)
            if version==4:
                for row in speed_timing_diagnostic_rows(reader):
                    if accumulator.db.execute('SELECT 1 FROM speed WHERE id=?',(row['id'],)).fetchone():
                        raise SnapshotIntegrityError('Measurement appears in both known and unknown timing populations')
            for computed,retained in zip_longest(accumulator.rows(),reader.rows('speed_summary')):
                if computed!=retained:raise SnapshotIntegrityError('Retained speed summary does not reconcile with raw evidence')
                yield retained
        finally:accumulator.close()


def speed_timing_diagnostic_rows(reader):
    """Only the separately frozen ingestion diagnostic universe, never known N."""
    if reader.descriptor['schema_version']!=4:return
    scope=reader.manifest['provenance']['speed_timing_diagnostic_scope']
    for row in reader.rows('speed_timing_diagnostics'):
        if row['camera_id'] not in scope['camera_ids'] or not aware(scope['start'])<=aware(row['created_at'])<aware(scope['end']):
            raise SnapshotIntegrityError('Unknown timing row lies outside its ingestion diagnostic scope')
        yield row


def turning_key(row):
    return canonical([row.get('camera_id'), row.get('configuration_id'), row.get('route') or 'UNKNOWN']).decode()


def turning_rows(counts):
    """One stable source number per camera and immutable turning configuration."""
    sources = {}
    for key, count in counts:
        camera, config, route = json.loads(key)
        index = sources.setdefault((camera, config), len(sources) + 1)
        yield dict(source_index=index, camera_id=camera, configuration_id=config, route=route,
                   observed_turning_events=count)


class Summaries:
    """Disk-backed grouping keeps identity/label populations out of process memory."""
    def __init__(self,path,timezone_name):
        self.db=sqlite3.connect(path);self.zone=ZoneInfo(timezone_name)
        self.db.execute('PRAGMA cache_size=-2048')
        self.db.execute('CREATE TABLE totals(kind TEXT,k TEXT,n INTEGER,PRIMARY KEY(kind,k))')
        self.db.execute('CREATE TABLE sources(g TEXT PRIMARY KEY,body TEXT)')
        self.db.execute('CREATE TABLE turns(config TEXT,at REAL,origin TEXT,destination TEXT,turn TEXT,label TEXT)')
        self.db.execute('CREATE INDEX turn_lookup ON turns(config,at)')
        self.db.execute('CREATE TABLE coverage(config TEXT,at REAL,n INTEGER)')

    def add(self,kind,key,n=1):
        self.db.execute('INSERT INTO totals VALUES(?,?,?) ON CONFLICT(kind,k) DO UPDATE SET n=n+excluded.n',(kind,key,n))

    def event(self,row):
        at=aware(row['occurred_at']).astimezone(self.zone)
        source={key:row[key] for key in SOURCE_COLUMNS};group=digest(source)
        self.db.execute('INSERT INTO sources VALUES(?,?) ON CONFLICT(g) DO NOTHING',(group,canonical(source).decode('utf-8')))
        for minutes in (15,60,1440):
            bucket=at.date().isoformat() if minutes==1440 else at.replace(minute=(at.minute//minutes)*minutes,second=0,microsecond=0).isoformat()
            self.add(str(minutes),canonical([group,bucket,source]).decode('utf-8'))
        self.add('class',row['study_class'] or 'UNKNOWN')

    def turn(self,row):
        self.add('route',turning_key(row))
        self.db.execute('INSERT INTO turns VALUES(?,?,?,?,?,?)',(row['configuration_id'],aware(row['occurred_at']).timestamp(),row['from_approach'],row['to_approach'],row['turn'],row['observed_label']))

    def coverage(self,row,start,end):
        at=aware(row['bucket_start'])
        if start<=at and at.timestamp()+900<=end.timestamp():
            self.db.execute('INSERT INTO coverage VALUES(?,?,?)',(row['configuration_id'],at.timestamp(),row['analysed_frames']))

    def volume_rows(self):
        previous_kind=None;previous_group=None;index=0
        for kind,key,n in self.db.execute("SELECT kind,k,n FROM totals WHERE kind IN ('15','60','1440') ORDER BY CAST(kind AS INTEGER),k"):
            group,bucket,source=json.loads(key)
            if kind!=previous_kind:index=0;previous_group=None;previous_kind=kind
            if group!=previous_group:index+=1;previous_group=group
            yield {'interval_minutes':int(kind),'source_index':index,'source_group':group,**source,'bucket_start_local':bucket,
                'observed_passages':n,'coverage':'not_certified','timezone':self.zone.key}

    def source_rows(self):
        for index,(group,body) in enumerate(self.db.execute('SELECT g,body FROM sources ORDER BY g'),1):
            yield {'source_index':index,'source_group':group,**json.loads(body)}

    def source_count(self):return self.db.execute('SELECT COUNT(*) FROM sources').fetchone()[0]

    def volume_count(self):
        return self.db.execute("SELECT COUNT(*) FROM totals WHERE kind IN ('15','60','1440')").fetchone()[0]

    def volume_totals(self):
        return {str(minutes):self.db.execute('SELECT COALESCE(SUM(n),0) FROM totals WHERE kind=?',(str(minutes),)).fetchone()[0] for minutes in (15,60,1440)}

    def tables(self):
        from itertools import islice
        volumes=list(islice(self.volume_rows(),100))
        routes=list(turning_rows(self.db.execute("SELECT k,n FROM totals WHERE kind='route' ORDER BY k LIMIT 10001")))
        classes=[{'study_class':key,'observed_passages':n,'classifier_acceptance':'unverified'} for key,n in self.db.execute("SELECT k,n FROM totals WHERE kind='class' ORDER BY k LIMIT 6")]
        # Full volume groups remain on disk; PDF holds an explicitly labelled preview.
        if len(routes)>10000 or len(classes)>5: raise ValueError('Summary domain exceeds explicit bound')
        return {'volumes':volumes,'turning_summary':routes,'class_summary':classes}

    def close(self): self.db.close()
