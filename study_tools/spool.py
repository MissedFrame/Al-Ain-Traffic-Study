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
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from dataset_tools.paths import _absolute_path_without_reparse, safe_file
from .contracts import canonical, digest, aware, CLASSES, MAX_BYTES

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
RAW_COLUMNS = {
 'events': ['id','occurred_at','session_id','camera_id','track_id','line_id','source_track_id','direction','line_version','line_config_sha256','observed_label','route','study_class','reference_id','context_sha256'],
 'turning_events': ['id','occurred_at','exited_at','session_id','camera_id','track_id','configuration_id','source_track_id','route','from_approach','to_approach','turn','observed_label','study_class','reference_id','config_sha256'],
 'assessments': ['id','session_id','camera_id','source_track_id','assessment_status','study_class','payload_sha256','completed_at','bundle_id','taxonomy_version'],
}
ANCILLARY = {'sites','cameras','counting_lines','turning_configurations','models','sessions',
             'passage_coverage_buckets','turning_coverage_buckets','turning_analysis'}
TABLES = set(RAW_COLUMNS) | ANCILLARY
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


def validate_row(name,row,columns):
    if type(row) is not dict or set(row)!=set(columns):
        raise ValueError('Snapshot row does not match declared columns')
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
    def __init__(self,root,study):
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
        if name not in TABLES or name in {row['name'] for row in self.entries}:
            raise ValueError('Unexpected/duplicate snapshot table')
        if not columns or len(set(columns))!=len(columns) or not set(order)<=set(columns):
            raise ValueError('Invalid snapshot table columns/order')
        count=0;size=0;hashed=hashlib.sha256();previous=None
        with (self.path/(name+'.jsonl')).open('xb') as handle:
            for value in rows:
                row=normalized(dict(value));validate_row(name,row,columns)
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
        counts={name:next(row['rows'] for row in self.entries if row['name']==name) for name in RAW_COLUMNS}
        manifest={'schema_version':2,'storage':'jsonl_spool','snapshot_id':self.snapshot_id,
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
        return {'schema_version':2,'storage':'jsonl_spool','snapshot_id':self.snapshot_id,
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
        for key,value in [('schema_version',2),('storage','jsonl_spool'),('study_id',study_id),('revision',study['revision']),('input_sha256',digest(study))]:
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
        entries=self.manifest.get('tables')
        if type(entries) is not list or len(entries)>MAX_TABLES: raise ValueError('Snapshot table inventory exceeds bound')
        self.entries={}
        for entry in entries:
            name=entry['name']
            if name not in TABLES or name in self.entries: raise ValueError('Snapshot table inventory conflict')
            if name in RAW_COLUMNS and entry['columns']!=RAW_COLUMNS[name]: raise ValueError('Snapshot raw column schema mismatch')
            if not entry['order'] or not set(entry['order'])<=set(entry['columns']): raise ValueError('Snapshot ordering schema mismatch')
            if type(entry['rows']) is not int or entry['rows']<0 or type(entry['bytes']) is not int or entry['bytes']<0: raise ValueError('Invalid snapshot table counts')
            self.entries[name]=entry
        if not set(RAW_COLUMNS)<=set(self.entries): raise ValueError('Snapshot raw population missing')
        for name in RAW_COLUMNS:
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
                row=json.loads(data);validate_row(name,row,entry['columns'])
                if canonical(row)+b'\n'!=data: raise ValueError('Snapshot member is not canonical finite JSONL')
                key=tuple(row[column] for column in entry['order'])
                if previous is not None and key<=previous: raise ValueError('Snapshot row identity/order conflict')
                previous=key;yield row
        if size!=entry['bytes'] or count!=entry['rows'] or hashed.hexdigest()!=entry['sha256']:
            raise ValueError('Snapshot member hash/count mismatch')

    def verify(self):
        for name in self.entries:
            for _ in self.rows(name): pass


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
        self.add('route',row['route'] or 'UNKNOWN')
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
        routes=[{'route':key,'observed_turning_events':n} for key,n in self.db.execute("SELECT k,n FROM totals WHERE kind='route' ORDER BY k LIMIT 10001")]
        classes=[{'study_class':key,'observed_passages':n,'classifier_acceptance':'unverified'} for key,n in self.db.execute("SELECT k,n FROM totals WHERE kind='class' ORDER BY k LIMIT 6")]
        # Full volume groups remain on disk; PDF holds an explicitly labelled preview.
        if len(routes)>10000 or len(classes)>5: raise ValueError('Summary domain exceeds explicit bound')
        return {'volumes':volumes,'turning_summary':routes,'class_summary':classes}

    def close(self): self.db.close()
