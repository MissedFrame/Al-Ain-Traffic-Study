"""Explicit prototype input contracts; declarations are not authenticated review.

Historical report contracts remain separate. This module's core validators do not
query reviews, resolve runs or reinterpret model predictions.
"""
from __future__ import annotations

import copy
from collections import Counter
import hashlib
import re
from uuid import UUID

PROTOTYPE_PROFILE = 'review_assisted_prototype'
PROTOTYPE_STUDY_VERSION = 3
PROTOTYPE_SNAPSHOT_VERSION = 5
ENTRY_ORIGINS = frozenset({'operator_entry', 'automated_walkthrough', 'synthetic_fixture'})
REPORT_ORIGINS = ('operator_entry', 'automated_walkthrough', 'synthetic_fixture', 'unreviewed')
AUTOMATED_ACTOR = 'Automated prototype walkthrough'
PROFILE_FIELDS = frozenset({'version', 'profile', 'run_id', 'run_manifest_sha256',
                            'expected_review_selection_sha256'})
NARRATIVE_FIELDS = frozenset({'version', 'methodology', 'findings', 'recommendations',
                              'actor', 'entry_origin'})
NARRATIVE_SECTIONS = ('methodology', 'findings', 'recommendations')
NARRATIVE_TEXT_LIMIT = 16000
PROTOTYPE_CELL_ENCODING_PREFIX = 'PROTOTYPE_JSON:'
PROTOTYPE_CELL_ENCODING = {
    'schema_version':1,'name':'prototype_tagged_json_string',
    'prefix':PROTOTYPE_CELL_ENCODING_PREFIX,'applies_to':['csv','xlsx'],
    'trigger':'xml_1_0_forbidden_or_formula_prefix_or_reserved_prefix',
    'decode':'Remove one prefix and parse one JSON string; never recursively decode',
    'raw_snapshot_unchanged':True,'null_cell':'empty','non_text_values':'unchanged'}
REVIEW_SELECTION_COLUMNS = ['track_id', 'camera_id', 'session_id', 'source_track_id',
                            'operation_id', 'review_revision', 'study_class', 'status']
OPERATOR_REVIEW_COLUMNS = ['operation_id', 'track_id', 'review_revision', 'schema_version',
    'canonical_request_sha256', 'target_identity', 'target_identity_sha256', 'study_class',
    'status', 'actor', 'entry_origin', 'reason', 'recorded_at', 'observed_label',
    'test_only', 'field_accepted']
PROTOTYPE_SNAPSHOT_TABLES = ('events','turning_events','assessments','operator_reviews',
    'review_selections','sites','cameras','counting_lines','turning_configurations',
    'models','sessions','passage_coverage_buckets','turning_coverage_buckets','turning_analysis')


def is_prototype(document):
    """Dispatch by explicit study version, never a permissive profile hint."""
    return (type(document) is dict and type(document.get('schema_version')) is int
            and document['schema_version'] == PROTOTYPE_STUDY_VERSION)


def _fields(value, expected, name):
    if type(value) is not dict or set(value) != expected:
        raise ValueError(f'{name} requires exact versioned fields')


def _version(value, name):
    if type(value) is not int or value != 1:
        raise ValueError(f'Unsupported {name} version')


def _uuid(value, name):
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError(f'{name} requires canonical UUID') from None


def _sha(value, name, *, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not str or re.fullmatch('[0-9a-f]{64}', value) is None:
        raise ValueError(f'{name} requires lowercase SHA256')


def validate_profile(profile):
    _fields(profile, PROFILE_FIELDS, 'Prototype profile')
    _version(profile['version'], 'prototype profile')
    if profile['profile'] != PROTOTYPE_PROFILE:
        raise ValueError('Unsupported prototype profile')
    _uuid(profile['run_id'], 'Prototype run')
    _sha(profile['run_manifest_sha256'], 'Run manifest hash')
    _sha(profile['expected_review_selection_sha256'], 'Review selection hash', nullable=True)
    return copy.deepcopy(profile)


def validate_narrative(narrative):
    _fields(narrative, NARRATIVE_FIELDS, 'Prototype narrative')
    _version(narrative['version'], 'narrative')
    for name in NARRATIVE_SECTIONS:
        value = narrative[name]
        if (type(value) is not str or len(value) > NARRATIVE_TEXT_LIMIT
                or any((ord(char) < 32 and char not in '\t\r\n') or ord(char) == 127
                       for char in value)):
            raise ValueError(f'{name} requires bounded plain text')
        try:
            value.encode('utf-8')
        except UnicodeError:
            raise ValueError(f'{name} requires valid Unicode text') from None
    actor = narrative['actor']
    if (type(actor) is not str or not actor.strip() or len(actor) > 120
            or not actor.isprintable()):
        raise ValueError('Narrative actor requires a bounded declared label')
    if type(narrative['entry_origin']) is not str or narrative['entry_origin'] not in ENTRY_ORIGINS:
        raise ValueError('Narrative entry origin is required')
    if narrative['entry_origin'] == 'automated_walkthrough' and actor != AUTOMATED_ACTOR:
        raise ValueError('Automated narrative must identify the prototype walkthrough')
    return copy.deepcopy(narrative)


def validate_prototype_fields(document):
    if not is_prototype(document):
        raise ValueError('Prototype fields require explicit study schema3')
    validate_profile(document.get('prototype_profile'))
    validate_narrative(document.get('narrative'))
    if document.get('speed_samples') != [] or document.get('calibrations') != []:
        raise ValueError('Prototype excludes speed samples and calibrations')


def _xml_forbidden(character):
    code=ord(character)
    return not (code in (9,10,13) or 32<=code<=0xd7ff or 0xe000<=code<=0xfffd or 0x10000<=code<=0x10ffff)


def prototype_cell_encode(value):
    """Reversible prototype text presentation, with no mutation of raw evidence."""
    import json
    if value is None:return ''
    if type(value) in (dict,list):
        value=json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False)
    if type(value) is str:
        if (any(_xml_forbidden(char) for char in value)
                or value.lstrip().startswith(('=','+','-','@'))
                or value.startswith(PROTOTYPE_CELL_ENCODING_PREFIX)):
            literal=json.dumps(value,ensure_ascii=False)
            # JSON already escapes C0 controls. XML additionally forbids lone
            # surrogates and U+FFFE/U+FFFF; retain those as JSON escapes too.
            literal=''.join('\\u'+format(ord(char),'04x') if _xml_forbidden(char) else char for char in literal)
            value=PROTOTYPE_CELL_ENCODING_PREFIX+literal
        if len(value)>32767:raise ValueError('Encoded prototype text exceeds Excel32767-character cell bound')
    return value


def prototype_cell_decode(value):
    """Recover one original text value; a literal tag is never decoded twice."""
    import json
    if type(value) is str and value.startswith(PROTOTYPE_CELL_ENCODING_PREFIX):
        try:decoded=json.loads(value[len(PROTOTYPE_CELL_ENCODING_PREFIX):])
        except (ValueError,TypeError):raise ValueError('Malformed prototype text-cell encoding') from None
        if type(decoded) is not str:raise ValueError('Prototype text-cell encoding requires a JSON string')
        return decoded
    return value


def validate_review_selection_row(row):
    _fields(row,set(REVIEW_SELECTION_COLUMNS),'Review selection')
    for key in ('track_id','camera_id','session_id'):_uuid(row[key],key)
    if type(row['source_track_id']) is not int or not 1<=row['source_track_id']<2**63:
        raise ValueError('Review selection requires positive source track')
    if row['operation_id'] is None:
        if row['review_revision'] is not None or row['study_class'] is not None or row['status']!='unreviewed':
            raise ValueError('Unreviewed selection must retain a null head')
    else:
        _uuid(row['operation_id'],'Review operation')
        if type(row['review_revision']) is not int or not 1<=row['review_revision']<2**63:
            raise ValueError('Invalid selected review revision')
        if row['status'] not in ('assigned','unresolved') or (row['status']=='assigned')!=(row['study_class'] is not None):
            raise ValueError('Review selection status/class conflict')
    if row['study_class'] is not None and row['study_class'] not in ('LV','MV','HV','MC'):
        raise ValueError('Invalid reviewed study class')


def validate_operator_review_row(row):
    from .contracts import aware, digest
    _fields(row,set(OPERATOR_REVIEW_COLUMNS),'Operator review')
    _version(row['schema_version'],'operator review')
    _uuid(row['operation_id'],'Review operation');_uuid(row['track_id'],'Review track')
    for key in ('canonical_request_sha256','target_identity_sha256'):_sha(row[key],key)
    target=row['target_identity']
    _fields(target,{'track_id','camera_id','session_id','source_track_id','detector_model_id'},'Review target')
    for key in ('track_id','camera_id'):_uuid(target[key],key)
    for key in ('session_id','detector_model_id'):
        if target[key] is not None:_uuid(target[key],key)
    if target['source_track_id'] is not None and (type(target['source_track_id']) is not int or not 1<=target['source_track_id']<2**63):
        raise ValueError('Invalid review target source track')
    if target['track_id']!=row['track_id'] or digest(target)!=row['target_identity_sha256']:
        raise ValueError('Review target identity hash mismatch')
    if type(row['review_revision']) is not int or not 1<=row['review_revision']<2**63:
        raise ValueError('Invalid operator review revision')
    if row['status'] not in ('assigned','unresolved') or (row['status']=='assigned')!=(row['study_class'] is not None):
        raise ValueError('Operator review status/class conflict')
    if row['study_class'] is not None and row['study_class'] not in ('LV','MV','HV','MC'):
        raise ValueError('Invalid operator review class')
    if (type(row['actor']) is not str or not row['actor'].strip() or len(row['actor'])>120 or not row['actor'].isprintable()
            or type(row['entry_origin']) is not str or row['entry_origin'] not in ENTRY_ORIGINS):
        raise ValueError('Invalid operator review attribution')
    if row['entry_origin']=='automated_walkthrough' and row['actor']!=AUTOMATED_ACTOR:
        raise ValueError('Automated review attribution conflict')
    if type(row['reason']) is not str or not row['reason'].strip() or len(row['reason'])>1024 or '\x00' in row['reason']:
        raise ValueError('Invalid operator review reason')
    aware(row['recorded_at'])
    if row['observed_label'] is not None and (type(row['observed_label']) is not str or len(row['observed_label'])>24):
        raise ValueError('Invalid retained generic label')
    if row['test_only'] is not True or row['field_accepted'] is not False:
        raise ValueError('Operator review is experimental, not field acceptance')


def review_selection_sha256(rows):
    from .contracts import canonical
    hashed=hashlib.sha256();previous=None
    for row in rows:
        validate_review_selection_row(row)
        if previous is not None and row['track_id']<=previous:
            raise ValueError('Review selections require unique track order')
        previous=row['track_id'];hashed.update(canonical(row)+b'\n')
    return hashed.hexdigest()


LIVE_RUN_BINDING_FIELDS = frozenset({'version','source_kind','capture_origin','run_id',
    'run_manifest_sha256','final_status_sha256','camera_id','session_id','model_id','model_sha256',
    'config_sha256','geometry_revision','geometry_sha256','geometry_effective_frame_id',
    'source_epoch','clock_basis','source_manifest_sha256','observed_start','observed_end',
    'processed_frames','accepted_frames','rejected_frames','persisted_passages','persisted_turns',
    'state','drain_state','retention','test_only','field_accepted'})
LIVE_SOURCE_FIELDS = ('source_kind','capture_origin','clock_basis','source_epoch',
    'source_manifest_sha256','geometry_revision','geometry_sha256',
    'geometry_effective_frame_id','config_sha256')


def validate_live_run_binding(run,profile,selection):
    """Version2 is a closed live geometry segment, never a recorded-file alias.

    The injected resolver independently verifies durable evidence and PG closure.
    This validator checks the frozen public binding and exact study selection.
    """
    from .contracts import aware
    _fields(run,LIVE_RUN_BINDING_FIELDS,'Closed live run binding')
    if type(run['version']) is not int or run['version']!=2:
        raise ValueError('Unsupported closed live run binding version')
    for key in ('run_id','camera_id','session_id','model_id','source_epoch'):_uuid(run[key],key)
    for key in ('run_manifest_sha256','final_status_sha256','model_sha256','config_sha256',
                'geometry_sha256','source_manifest_sha256'):_sha(run[key],key)
    if (run['source_kind']!='browser_live' or run['capture_origin'] not in ('browser_video','automated_fixture')
            or run['clock_basis']!='server_receive_utc' or run['retention'] is not None
            or run['run_id']!=profile['run_id'] or run['run_manifest_sha256']!=profile['run_manifest_sha256']
            or selection['camera_ids']!=[run['camera_id']] or run['state'] not in ('completed','stopped')
            or run['drain_state']!='drained' or run['test_only'] is not True or run['field_accepted'] is not False):
        raise ValueError('Live reports require the exact configured closed drained segment and receive clock')
    for key in ('geometry_revision','geometry_effective_frame_id'):
        if type(run[key]) is not int or not 1<=run[key]<2**53:
            raise ValueError('Live geometry requires a positive safe revision and activation frame')
    for key in ('processed_frames','accepted_frames','rejected_frames','persisted_passages','persisted_turns'):
        if type(run[key]) is not int or not 0<=run[key]<2**53:
            raise ValueError('Invalid live run population count')
    if run['accepted_frames']<=0 or run['accepted_frames']>run['processed_frames']:
        raise ValueError('Closed live report requires actual accepted frames')
    start,end=aware(selection['start']),aware(selection['end'])
    if end<=start or (end-start).total_seconds()>31*86400:
        raise ValueError('Prototype selection requires ordered bounds within31days')
    if run['observed_start'] is None or run['observed_end'] is None:
        raise ValueError('Accepted live frames require receive-observed bounds')
    if aware(run['observed_end'])<aware(run['observed_start']):
        raise ValueError('Live receive-observed bounds must not reverse')
    return copy.deepcopy(run)


def live_source_provenance(run):
    """JSON frozen in snapshot, evaluation and package only for live version2."""
    if type(run) is not dict or type(run.get('version')) is not int or run['version']!=2:
        raise ValueError('Live source provenance requires a version2 binding')
    return {'schema_version':1,**{key:copy.deepcopy(run[key]) for key in LIVE_SOURCE_FIELDS},
        'time_scope':'partial_server_receive_operational_evidence',
        'physical_capture_utc_verified':False,'native_pts_available':False,
        'retained_recording_available':False}


def is_unconfigured_import(run):
    """Identify the server-assigned namespace for track-only file runs."""
    return (type(run) is dict and type(run.get('version')) is int and run['version'] == 1
            and isinstance(run.get('input_id'), str) and re.fullmatch(r'import-[0-9a-f]{32}', run['input_id']) is not None)


def validate_run_binding(run,profile,selection):
    if type(run) is dict and type(run.get('version')) is int and run['version']==2:
        return validate_live_run_binding(run,profile,selection)
    from .contracts import aware
    expected={'version','run_id','run_manifest_sha256','final_status_sha256','camera_id','session_id',
        'input_id','input_sha256','model_id','model_sha256','config_sha256','origin','origin_kind',
        'source_epoch','first_pts','time_base_num','time_base_den','observed_start','observed_end',
        'processed_frames','accepted_frames','rejected_frames','persisted_passages','persisted_turns',
        'state','drain_state','retention','test_only','field_accepted'}
    _fields(run,expected,'Prototype run binding');_version(run['version'],'run binding')
    for key in ('run_id','camera_id','session_id','model_id'):_uuid(run[key],key)
    for key in ('run_manifest_sha256','final_status_sha256','input_sha256','model_sha256','config_sha256'):_sha(run[key],key)
    if (run['run_id']!=profile['run_id'] or run['run_manifest_sha256']!=profile['run_manifest_sha256']
            or selection['camera_ids']!=[run['camera_id']] or run['state'] not in ('completed','stopped')
            or run['drain_state']!='drained' or run['test_only'] is not True or run['field_accepted'] is not False):
        raise ValueError('Prototype requires the exact terminal drained run and selected camera')
    start,end=aware(selection['start']),aware(selection['end'])
    if end<=start or (end-start).total_seconds()>31*86400:raise ValueError('Prototype selection requires ordered bounds within31days')
    aware(run['origin'])
    if run['origin_kind'] not in ('test','recorded'):raise ValueError('Explicit declared origin kind required')
    for key in ('processed_frames','accepted_frames','rejected_frames','persisted_passages','persisted_turns'):
        if type(run[key]) is not int or run[key]<0:raise ValueError('Invalid run population count')
    if type(run['input_id']) is not str or not run['input_id'] or len(run['input_id'])>160:raise ValueError('Invalid run input identity')
    if is_unconfigured_import(run) and (run['persisted_passages'] or run['persisted_turns']):
        raise ValueError('Imported recordings without geometry cannot contain movement counts')
    for key in ('observed_start','observed_end'):
        if run[key] is not None:aware(run[key])
    if run['first_pts'] is not None and type(run['first_pts']) is not int:raise ValueError('Invalid native PTS')
    for key in ('time_base_num','time_base_den'):
        if run[key] is not None and (type(run[key]) is not int or run[key]<=0):raise ValueError('Invalid native time base')
    if run['source_epoch'] is not None and (type(run['source_epoch']) is not str or not run['source_epoch'] or len(run['source_epoch'])>160):
        raise ValueError('Invalid native epoch')
    if run['retention'] is not None:
        retention=run['retention']
        _fields(retention,{'mode','sha256','bytes','duration_seconds','duration_basis','manifest_sha256'},'Retained input')
        if retention['mode']!='retained_input_copy' or retention['duration_basis'] not in ('measured_metadata','declared','unknown'):
            raise ValueError('Invalid retention attribution')
        _sha(retention['sha256'],'Retained input hash');_sha(retention['manifest_sha256'],'Retention manifest hash')
        if retention['sha256']!=run['input_sha256'] or type(retention['bytes']) is not int or retention['bytes']<0:
            raise ValueError('Retention identity mismatch')
        from .contracts import finite_number
        finite_number(retention['duration_seconds'],'Retained duration',nullable=True)
    return copy.deepcopy(run)


def validate_snapshot_provenance(study,provenance):
    from .contracts import digest
    if not is_prototype(study) or provenance.get('authoritative') is not True:
        raise ValueError('Prototype requires authoritative snapshot5')
    if (provenance.get('selection')!=study['source_selection'] or provenance.get('state')!='read_only_snapshot'
            or provenance.get('transaction')!='repeatable_read_read_only'):
        raise ValueError('Prototype requires exact read-only source selection provenance')
    run=validate_run_binding(provenance.get('run'),study['prototype_profile'],study['source_selection'])
    if run['version']==2 and provenance.get('live_source')!=live_source_provenance(run):
        raise ValueError('Live snapshot source/clock/geometry provenance mismatch')
    for key,value in (('profile_sha256',digest(study['prototype_profile'])),('narrative_sha256',digest(study['narrative']))):
        if provenance.get(key)!=value:raise ValueError('Prototype saved input provenance mismatch')
    _sha(provenance.get('review_selection_sha256'),'Frozen review selection')
    expected=study['prototype_profile']['expected_review_selection_sha256']
    if expected is not None and provenance['review_selection_sha256']!=expected:
        raise ValueError('Prototype saved review cut changed')


_REPORT_CLASSES = ('LV', 'MV', 'HV', 'MC', 'UNKNOWN')
_MOVEMENT_UNAVAILABLE = 'Passage and turning counts are unavailable because this recording has no configured counting lines or turning gates.'
_UNCONFIGURED_MOVEMENT_TABLES = frozenset({
    'volumes', 'volume_sources', 'turning_summary', 'turning_class_summary',
    'comparison_daily', 'comparison_summary', 'comparison_status',
})


class PrototypeTables:
    """Complete retained-population verifier and disk-backed report iterators."""
    def __init__(self,root,study,snapshot):
        self.root=root;self.study=study;self.snapshot=snapshot;self.temporary=None
        self.summary_store=None;self.comparison=None;self.db=None

    def __enter__(self):
        import sqlite3
        try:
            self._prepare();return self
        except sqlite3.Error:
            self.__exit__(None,None,None)
            from .spool import SnapshotIntegrityError
            raise SnapshotIntegrityError('Prototype retained review identities or aggregation storage are invalid') from None
        except BaseException:
            self.__exit__(None,None,None);raise

    def _prepare(self):
        import json, sqlite3, tempfile
        from pathlib import Path
        from .contracts import canonical, digest, aware, validate_study
        from .spool import SpoolReader, Summaries, disk_preflight, SnapshotIntegrityError
        from .day_comparison import ComparisonAccumulator, TABLE_NAMES, COLUMNS
        self.study=validate_study(self.study)
        if not is_prototype(self.study) or self.snapshot.get('schema_version')!=5:
            raise SnapshotIntegrityError('Prototype requires retained snapshot5')
        self.reader=SpoolReader(self.root,self.study,self.snapshot)
        self.run=self.reader.manifest['provenance']['run']
        self.unconfigured=is_unconfigured_import(self.run)
        self.unavailable_tables=_UNCONFIGURED_MOVEMENT_TABLES if self.unconfigured else frozenset()
        if self.unconfigured and any(self.reader.entries[name]['rows'] for name in
                ('events', 'turning_events', 'passage_coverage_buckets', 'turning_coverage_buckets', 'turning_analysis')):
            raise SnapshotIntegrityError('Imported recording without geometry has retained movement evidence')
        parent=self.reader.directory.parent
        disk_preflight(parent)
        self.temporary=tempfile.TemporaryDirectory(prefix='.prototype-analysis-',dir=parent)
        scratch=Path(self.temporary.name)
        self.db=sqlite3.connect(scratch/'bindings.sqlite');self.db.execute('PRAGMA cache_size=-2048')
        self.db.execute('CREATE TABLE reviews(track TEXT PRIMARY KEY,op TEXT UNIQUE,body TEXT,matched INTEGER DEFAULT 0)')
        self.db.execute('CREATE TABLE selections(track TEXT PRIMARY KEY,body TEXT,matched INTEGER DEFAULT 0)')
        self.db.execute('CREATE TABLE turnclasses(config TEXT,route TEXT,class TEXT,n INTEGER,PRIMARY KEY(config,route,class))')
        for row in self.reader.rows('operator_reviews'):
            target=row['target_identity']
            if target['camera_id']!=self.run['camera_id'] or target['session_id']!=self.run['session_id'] or target['detector_model_id']!=self.run['model_id']:
                raise SnapshotIntegrityError('Retained review target escapes run identity')
            self.db.execute('INSERT INTO reviews(track,op,body) VALUES(?,?,?)',(row['track_id'],row['operation_id'],canonical(row).decode()))
        selected_classes=dict.fromkeys(_REPORT_CLASSES,0)
        reviewed_classes=dict.fromkeys(_REPORT_CLASSES,0)
        origin_counts=Counter()
        def selections():
            for row in self.reader.rows('review_selections'):
                if row['camera_id']!=self.run['camera_id'] or row['session_id']!=self.run['session_id']:
                    raise SnapshotIntegrityError('Retained review selection escapes run')
                found=self.db.execute('SELECT body FROM reviews WHERE track=?',(row['track_id'],)).fetchone()
                if row['operation_id'] is None:
                    if found is not None:raise SnapshotIntegrityError('Null head conflicts with retained review')
                    origin='unreviewed'
                else:
                    if found is None:raise SnapshotIntegrityError('Selected review operation is absent')
                    review=json.loads(found[0]);target=review['target_identity']
                    origin=review['entry_origin']
                    if (any(row[key]!=review[key] for key in ('operation_id','review_revision','study_class','status'))
                            or any(row[key]!=target[key] for key in ('track_id','camera_id','session_id','source_track_id'))):
                        raise SnapshotIntegrityError('Selected review identity/class/revision conflicts')
                    self.db.execute('UPDATE reviews SET matched=matched+1 WHERE track=?',(row['track_id'],))
                if self.unconfigured:
                    study_class=row['study_class'] or 'UNKNOWN'
                    selected_classes[study_class]+=1
                    reviewed_classes[study_class]+=int(row['operation_id'] is not None)
                    origin_counts[study_class,origin]+=1
                # Preserve the exact review cut bytes. Attribution is joined only in derived reports.
                body={**row,'entry_origin':origin}
                self.db.execute('INSERT INTO selections(track,body) VALUES(?,?)',(row['track_id'],canonical(body).decode()))
                yield row
        self.cut=review_selection_sha256(selections())
        if self.cut!=self.reader.manifest['provenance']['review_selection_sha256']:
            raise SnapshotIntegrityError('Retained review cut hash disagrees with provenance')
        if self.db.execute('SELECT COUNT(*) FROM reviews WHERE matched<>1').fetchone()[0]:
            raise SnapshotIntegrityError('Retained review population has orphan heads')
        self.summary_store=Summaries(scratch/'summaries.sqlite',self.study['timezone'])
        entry=self.reader.entries['events']
        self.comparison=ComparisonAccumulator(scratch/'comparison.sqlite',self.study,self.snapshot,entry['sha256'],entry['rows'])
        selection=self.study['source_selection'];start,end=aware(selection['start']),aware(selection['end'])
        for name in ('events','turning_events'):
            for index,row in enumerate(self.reader.rows(name)):
                if index%512==0:disk_preflight(scratch)
                if row['camera_id']!=self.run['camera_id'] or row['session_id']!=self.run['session_id'] or not start<=aware(row['occurred_at'])<end:
                    raise SnapshotIntegrityError('Retained occurrence escapes frozen run/time scope')
                match=self.db.execute('SELECT body FROM selections WHERE track=?',(row['track_id'],)).fetchone()
                if match is None:raise SnapshotIntegrityError('Occurrence lacks explicit review selection')
                chosen=json.loads(match[0])
                if any(row[key]!=chosen[key] for key in ('track_id','camera_id','session_id','source_track_id','study_class')):
                    raise SnapshotIntegrityError('Occurrence class/identity disagrees with review cut')
                self.db.execute('UPDATE selections SET matched=matched+1 WHERE track=?',(row['track_id'],))
                if name=='events':
                    self.summary_store.event(row);self.comparison.add_event(row)
                    origin_counts[row['study_class'] or 'UNKNOWN',chosen['entry_origin']]+=1
                else:
                    self.summary_store.turn(row)
                    self.db.execute('INSERT INTO turnclasses VALUES(?,?,?,1) ON CONFLICT(config,route,class) DO UPDATE SET n=n+1',
                        (row['configuration_id'],row['route'],row['study_class'] or 'UNKNOWN'))
        if not self.unconfigured and self.db.execute('SELECT COUNT(*) FROM selections WHERE matched=0').fetchone()[0]:
            raise SnapshotIntegrityError('Review cut contains tracks outside selected occurrences')
        self.comparison.finalize()
        for name in self.reader.entries:
            if name not in ('operator_reviews','review_selections','events','turning_events'):
                for _ in self.reader.rows(name):pass
        self.materialized=self.summary_store.tables()
        # Every allowed class remains explicit, including absent classes in this clip.
        counts={row['study_class']:row['observed_passages'] for row in self.materialized['class_summary']}
        self.materialized['class_summary']=[{'study_class':code,'observed_passages':counts.get(code,0),
            'classification_source':'frozen_review_selection','field_accepted':False} for code in ('LV','MV','HV','MC','UNKNOWN')]
        self.materialized['peak_eligibility']=copy.deepcopy(self.snapshot.get('peaks') or [
            {'period':period,'status':'no_candidate','observed_count':None,'reason':'No eligible complete observed window; not a certified survey peak'} for period in ('am','pm','site')])
        self.materialized['narrative']=[{'section':key,'text':self.study['narrative'][key],
            'actor':self.study['narrative']['actor'],'entry_origin':self.study['narrative']['entry_origin'],
            'saved_study_revision':self.study['revision'],'narrative_sha256':digest(self.study['narrative']),
            'test_only':True,'field_accepted':False} for key in NARRATIVE_SECTIONS]
        self.materialized['coverage_results']=[{'metric':'retention','value':self.run['retention']},
            {'metric':'observed_start','value':self.run['observed_start']},{'metric':'observed_end','value':self.run['observed_end']},
            {'metric':'duration_scope','value':'Partial decoded timestamp span; retained input copy is not a new recording or72h proof'},
            {'metric':'physical_utc_verified','value':False},{'metric':'coverage_certified','value':False}]
        if self.run['version']==2:
            self.materialized['coverage_results']=([
                {'metric':key,'value':value} for key,value in live_source_provenance(self.run).items()]+
                [{'metric':'observed_start','value':self.run['observed_start']},
                 {'metric':'observed_end','value':self.run['observed_end']},
                 {'metric':'duration_scope','value':'Partial server-receive timestamp span; no retained recording or physical capture-duration claim'},
                 {'metric':'coverage_certified','value':False}])
        self.materialized['recording_segments']=copy.deepcopy(self.study['recording_segments'])
        self.summary={'passages':self.snapshot['counts']['events'],'turning_occurrences':self.snapshot['counts']['turning_events'],
            'class_counts':{row['study_class']:row['observed_passages'] for row in self.materialized['class_summary']}}
        if (sum(self.summary['class_counts'].values())!=self.summary['passages']
                or any(value!=self.summary['passages'] for value in self.summary_store.volume_totals().values())
                or sum(row['observed_turning_events'] for row in self.materialized['turning_summary'])!=self.summary['turning_occurrences']):
            raise SnapshotIntegrityError('Prototype occurrence subtotal reconciliation failed')
        if self.unconfigured:
            self.summary={'passages':None,'turning_occurrences':None,'class_counts':dict.fromkeys(_REPORT_CLASSES),
                'coverage_state':'unconfigured','selected_tracks':sum(selected_classes.values()),
                'reviewed_tracks':sum(reviewed_classes.values())}
            self.materialized['class_summary']=[{'study_class':code,'observed_passages':None,
                'selected_tracks':selected_classes[code],'reviewed_tracks':reviewed_classes[code],
                'movement_status':'unavailable','classification_source':'frozen_review_selection',
                'field_accepted':False} for code in _REPORT_CLASSES]
            self.materialized['peak_eligibility']=[{'period':period,'status':'unavailable',
                'observed_count':None,'reason':_MOVEMENT_UNAVAILABLE} for period in ('am','pm','site')]
            self.materialized['coverage_results'].extend([
                {'metric':'movement_status','value':'unavailable'},
                {'metric':'movement_reason','value':_MOVEMENT_UNAVAILABLE},
                {'metric':'selected_tracks','value':self.summary['selected_tracks']},
                {'metric':'reviewed_tracks','value':self.summary['reviewed_tracks']},
            ])
        for row in self.materialized['class_summary']:
            attribution={origin:origin_counts[row['study_class'],origin] for origin in REPORT_ORIGINS}
            if sum(attribution.values())!=row['selected_tracks' if self.unconfigured else 'observed_passages']:
                raise SnapshotIntegrityError('Review origin subtotal reconciliation failed')
            row.update(attribution)
        self.raw_names={'raw_passages':'events','raw_turning_events':'turning_events','raw_assessments':'assessments',
            'operator_reviews':'operator_reviews','review_selections':'review_selections',
            'passage_coverage_buckets':'passage_coverage_buckets','turning_coverage_buckets':'turning_coverage_buckets'}
        self.comparison_names=TABLE_NAMES;self.comparison_columns=COLUMNS
        self.table_names=(*self.raw_names,'volumes','volume_sources','class_summary','turning_summary','turning_class_summary',
            'peak_eligibility',*TABLE_NAMES,'coverage_results','recording_segments','narrative')

    def count(self,name):
        if name in self.unavailable_tables:return 1
        if name in self.raw_names:return self.reader.entries[self.raw_names[name]]['rows']
        if name=='volumes':return self.summary_store.volume_count()
        if name=='volume_sources':return self.summary_store.source_count()
        if name=='turning_class_summary':return self.db.execute('SELECT COUNT(*) FROM turnclasses').fetchone()[0]
        if name in self.comparison_names:return self.comparison.count(name)
        return len(self.materialized[name])

    def columns(self,name):
        columns=self._columns(name)
        if name in self.unavailable_tables:return list(dict.fromkeys([*columns,'status','reason']))
        return columns

    def _columns(self,name):
        from .spool import VOLUME_COLUMNS,SOURCE_MAP_COLUMNS
        if name in ('raw_passages','raw_turning_events'):
            return [*self.reader.entries[self.raw_names[name]]['columns'],'entry_origin']
        if name in self.raw_names:return list(self.reader.entries[self.raw_names[name]]['columns'])
        if name=='volumes':return list(VOLUME_COLUMNS)
        if name=='volume_sources':return list(SOURCE_MAP_COLUMNS)
        if name=='turning_class_summary':return ['configuration_id','route','study_class','observed_turning_events']
        if name in self.comparison_names:return list(self.comparison_columns[name])
        return sorted({key for row in self.materialized[name] for key in row}) or ['status']

    def rows(self,name):
        if name in self.unavailable_tables:
            yield {'status':'unavailable','reason':_MOVEMENT_UNAVAILABLE}
        elif name in ('raw_passages','raw_turning_events'):
            import json
            for row in self.reader.rows(self.raw_names[name]):
                body=self.db.execute('SELECT body FROM selections WHERE track=?',(row['track_id'],)).fetchone()[0]
                yield {**row,'entry_origin':json.loads(body)['entry_origin']}
        elif name in self.raw_names:yield from self.reader.rows(self.raw_names[name])
        elif name=='volumes':yield from self.summary_store.volume_rows()
        elif name=='volume_sources':yield from self.summary_store.source_rows()
        elif name=='turning_class_summary':
            for config,route,klass,n in self.db.execute('SELECT config,route,class,n FROM turnclasses ORDER BY config,route,class'):
                yield {'configuration_id':config,'route':route,'study_class':klass,'observed_turning_events':n}
        elif name in self.comparison_names:yield from self.comparison.rows(name)
        else:yield from self.materialized[name]

    def previews(self):
        from itertools import islice
        from .contracts import canonical
        names=('volumes','class_summary','turning_summary','turning_class_summary','peak_eligibility',
            *self.comparison_names,'coverage_results','narrative')
        def cell(value):
            return canonical(value).decode() if type(value) in (dict,list) else value
        return [{'name':name,'columns':self.columns(name),
            'rows':[[cell(row.get(key)) for key in self.columns(name)] for row in islice(self.rows(name),100)],
            'total_rows':self.count(name),'preview_limit':100} for name in names]

    def __exit__(self,*args):
        if self.comparison is not None:self.comparison.close();self.comparison=None
        if self.summary_store is not None:self.summary_store.close();self.summary_store=None
        if self.db is not None:self.db.close();self.db=None
        if self.temporary is not None:self.temporary.cleanup();self.temporary=None


PROTOTYPE_LIMITATIONS = [
    'TEST_ONLY prototype; operator attribution is declared, not authenticated human validation, ground truth or engineering approval.',
    'Automated prototype walkthrough entries are automated demonstrations, not a person or evidence of classifier accuracy.',
    'Passage occurrences and turning occurrences are separate populations; raw generic model labels remain unchanged.',
    'Declared file origin and native source timeline do not authenticate physical UTC. Short partial coverage is not72h or full-day demand.',
    'Day comparison is descriptive over contributing dates; missing observations remain unknown. No certified survey peak or field acceptance.']


def prototype_limitations(run):
    if is_unconfigured_import(run):
        return [*PROTOTYPE_LIMITATIONS,_MOVEMENT_UNAVAILABLE,
            'Capture date is unknown. Report timestamps use a synthetic origin to represent elapsed video time.',
            'Selected tracks and operator reviews describe tracked objects within this run and time window.']
    if run['version']==1:
        return list(PROTOTYPE_LIMITATIONS)
    return [*PROTOTYPE_LIMITATIONS[:3],
        'Live segment uses server-receive UTC for operational counts and local-day attribution, not physical capture UTC or native PTS. Browser media time is diagnostic only.',
        'Capture origin is declared '+run['capture_origin']+'; automated_fixture means software replay, not USB camera capture or human validation.',
        'Only frames after the acknowledged geometry activation contribute. No pregeometry backfill, retained recording duration, continuous72h or full-day demand is established.',
        PROTOTYPE_LIMITATIONS[4]]


def _prototype_diagram(path, data):
    from .reporting import _diagram
    if not data.unconfigured:
        _diagram(path,data.materialized['turning_summary'])
        return
    path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="660" height="74" viewBox="0 0 660 74">'
        '<title>Turning movement diagram unavailable</title><rect width="660" height="74" fill="white"/>'
        '<text x="16" y="30" font-family="sans-serif" font-size="16">Turning movements unavailable</text>'
        '<text x="16" y="54" font-family="sans-serif" font-size="14">No turning gates were configured for this recording.</text></svg>',
        encoding='utf-8')


def evaluate_prototype(study,project_root,snapshot):
    from pathlib import Path
    from .contracts import digest
    with PrototypeTables(project_root,study,snapshot) as data:
        path=Path(data.temporary.name)/'turning.svg';_prototype_diagram(path,data)
        result={'schema_version':1,'report_type':'prototype_evaluation','study_id':study['study_id'],
            'revision':study['revision'],'input_sha256':digest(study),'state':'prototype_draft','field_acceptance':False,
            'snapshot':snapshot,'review_selection_sha256':data.cut,'narrative_sha256':digest(study['narrative']),
            'profile':copy.deepcopy(study['prototype_profile']),'run':copy.deepcopy(data.run),'summary':data.summary,
            'tables':data.previews(),'turning_diagram_svg':path.read_text('utf-8'),
            'limitations':prototype_limitations(data.run),'blockers':['field_acceptance_not_established']}
        if data.run['version']==2:result['live_source']=live_source_provenance(data.run)
        return result


def _prototype_pdf(path,study,evaluation,data):
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle
    from .reporting import _pdf_diagram, _turning_sources
    from .contracts import digest
    styles=getSampleStyleSheet();styles.add(ParagraphStyle(name='PrototypeCell',parent=styles['BodyText'],fontSize=8,leading=10))
    story=[]
    def paragraph(value,style='BodyText'):
        story.extend([Paragraph(escape(str(value)).replace('\n','<br/>'),styles[style]),Spacer(1,7)])
    paragraph('DRAFT — '+study['name'],'Title');paragraph(study['site']+' / '+study['timezone'])
    paragraph('Saved study revision '+str(study['revision'])+'; review-assisted prototype')
    for key,value in (('Input SHA256',digest(study)),('Snapshot SHA256',evaluation['snapshot']['manifest_sha256']),
        ('Review selection SHA256',data.cut),('Narrative SHA256',digest(study['narrative'])),('Run',data.run['run_id'])):
        paragraph(key+': '+value)
    for text in prototype_limitations(data.run):paragraph(text)
    for section in NARRATIVE_SECTIONS:
        paragraph(section.capitalize(),'Heading1');paragraph(study['narrative'][section] or 'Not supplied')
    paragraph('Narrative attribution: '+study['narrative']['actor']+' / '+study['narrative']['entry_origin']+'. Declared attribution only.')
    paragraph('Reconciliation','Heading1')
    if data.unconfigured:
        paragraph(_MOVEMENT_UNAVAILABLE)
        paragraph(f"Selected tracks {data.summary['selected_tracks']} · reviewed tracks {data.summary['reviewed_tracks']}")
    else:
        paragraph('Selected passage occurrences: '+str(data.summary['passages'])+'; separate turning occurrences: '+str(data.summary['turning_occurrences']))
    paragraph('Each class total includes all selected origins. The operator entry column isolates declared operator decisions. Automated walkthroughs and synthetic fixtures remain separate.')
    paragraph('Tables below preview up to 100 rows. Editable tables retain source UUIDs and configuration hashes. Omitted periods have unknown coverage.')
    choices={
        'volumes':['interval_minutes','source_index','bucket_start_local','observed_passages','coverage'],
        'class_summary':['study_class','observed_passages',*REPORT_ORIGINS],
        'turning_summary':['source_index','route','observed_turning_events'],
        'turning_class_summary':['route','study_class','observed_turning_events'],
        'peak_eligibility':['period','status','observed_count','reason'],
        'comparison_daily':['source_index','local_date','day_kind','observed_passages','coverage'],
        'comparison_summary':['source_index','day_kind','contributing_date_count','observed_passages','mean_observed_passages_per_contributing_date','status'],
        'comparison_status':['state','reason','coverage'],
        'coverage_results':['metric','value']}
    if data.unconfigured:
        choices['class_summary']=['study_class','selected_tracks',*REPORT_ORIGINS]
    for preview in data.previews():
        name=preview['name']
        if name not in choices:continue
        paragraph(name.replace('_',' ').capitalize(),'Heading2')
        if name in data.unavailable_tables:
            paragraph(_MOVEMENT_UNAVAILABLE)
            continue
        paragraph('Preview '+str(len(preview['rows']))+' of '+str(preview['total_rows'])+' rows; full data in CSV/Excel.')
        columns=choices[name];indices=[preview['columns'].index(key) if key in preview['columns'] else None for key in columns]
        records=[[key.replace('_',' ') for key in columns]]+[[row[index] if index is not None else None for index in indices] for row in preview['rows']]
        if len(records)==1:paragraph('No scoped rows; missing coverage remains unknown.');continue
        cells=[[Paragraph(escape('' if value is None else str(value)),styles['PrototypeCell']) for value in row] for row in records]
        table=Table(cells,colWidths=[470/len(columns)]*len(columns),repeatRows=1,hAlign='LEFT')
        table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eaf0f4')),('VALIGN',(0,0),(-1,-1),'TOP'),('GRID',(0,0),(-1,-1),.3,colors.lightgrey)]))
        story.extend([table,Spacer(1,10)])
    if not data.unconfigured:
        paragraph('Turning movements by source','Heading1')
        for label,selected in _turning_sources(data.materialized['turning_summary']):
            paragraph(label)
            story.append(_pdf_diagram(selected))
    SimpleDocTemplate(str(path),pagesize=A4,title='DRAFT '+study['name'],author='Local Prototype').build(story)


def build_prototype_package(document,evaluation,destination,*,project_root,sheet_row_limit=1048575):
    import csv,json,os,shutil,tempfile
    from pathlib import Path
    from datetime import datetime,timezone
    from openpyxl import Workbook
    from dataset_tools.paths import _absolute_path_without_reparse
    from .contracts import canonical,digest,validate_study
    from .spool import disk_preflight,file_hash,durable_json,check_cancelled,SnapshotIntegrityError
    study=validate_study(document);destination=Path(destination);parent=_absolute_path_without_reparse(destination.parent)
    if not is_prototype(study) or study['prototype_profile']['expected_review_selection_sha256'] is None:
        raise SnapshotIntegrityError('Save the preview review cut before generating a prototype package')
    if (evaluation.get('report_type')!='prototype_evaluation' or evaluation.get('input_sha256')!=digest(study)
            or evaluation.get('study_id')!=study['study_id'] or evaluation.get('revision')!=study['revision']):
        raise SnapshotIntegrityError('Prototype evaluation does not match saved report input')
    if type(sheet_row_limit) is not int or not 1<=sheet_row_limit<=1048575:raise ValueError('Invalid Excel shard size')
    if destination.exists():raise FileExistsError('Package destination already exists')
    disk_preflight(parent)
    temporary=Path(tempfile.mkdtemp(prefix='.prototype-package-',dir=parent));workbook=None
    try:
        with PrototypeTables(project_root,study,evaluation['snapshot']) as data:
            if evaluation.get('review_selection_sha256')!=data.cut or evaluation.get('summary')!=data.summary:
                raise SnapshotIntegrityError('Prototype evaluation population disagrees with retained snapshot')
            if data.run['version']==2 and evaluation.get('live_source')!=live_source_provenance(data.run):
                raise SnapshotIntegrityError('Live evaluation source provenance disagrees with retained snapshot')
            bindings={'input_sha256':digest(study),'snapshot_id':data.snapshot['snapshot_id'],
                'snapshot_sha256':data.snapshot['manifest_sha256'],'profile_sha256':digest(study['prototype_profile']),
                'review_selection_sha256':data.cut,'narrative_sha256':digest(study['narrative']),
                'run_manifest_sha256':data.run['run_manifest_sha256'],'test_only':True,'field_accepted':False}
            if data.run['version']==2:
                bindings.update({'live_'+key:data.run[key] for key in
                    ('clock_basis','capture_origin','source_epoch','source_manifest_sha256',
                     'geometry_revision','geometry_sha256','geometry_effective_frame_id')})
            workbook=Workbook(write_only=True);table_manifest=[];generated_parts=0
            for name in data.table_names:
                table_bindings={**bindings,**data.comparison.bindings} if name in data.comparison_names else bindings
                columns=data.columns(name);output_columns=[*table_bindings,*columns];count=data.count(name)
                # Avoid duplicate headers where raw provenance already supplies these values.
                output_columns=list(dict.fromkeys(output_columns));parts=[];total=0;handle=None;part_count=0
                def open_part():
                    nonlocal handle,part_count,generated_parts
                    generated_parts+=1
                    if generated_parts>9900:raise ValueError('Prototype package exceeds CSV/shard-count bound')
                    part_count=0;part=len(parts)+1
                    filename=f'{name}-{part:04d}.csv' if count>sheet_row_limit else name+'.csv'
                    sheet_name=(name[:25]+f'_{part:04d}') if count>sheet_row_limit else name[:31]
                    handle=(temporary/filename).open('w',encoding='utf-8-sig',newline='')
                    writer=csv.writer(handle);writer.writerow(output_columns)
                    sheet=workbook.create_sheet(sheet_name);sheet.freeze_panes='A2';sheet.append(output_columns)
                    parts.append({'name':filename,'rows':0,'sheet':sheet_name,'xlsx_data_rows':0})
                    return writer,sheet
                writer,sheet=open_part()
                try:
                    for row in data.rows(name):
                        if total%512==0:disk_preflight(parent);check_cancelled()
                        if part_count==sheet_row_limit:
                            handle.flush();os.fsync(handle.fileno());handle.close();writer,sheet=open_part()
                        values={**table_bindings,**row}
                        if any(key in row and row[key]!=table_bindings[key] for key in table_bindings):
                            raise SnapshotIntegrityError('Editable row conflicts with frozen package binding')
                        cells=[prototype_cell_encode(values.get(key)) for key in output_columns]
                        writer.writerow(cells);sheet.append(cells);total+=1;part_count+=1
                        parts[-1]['rows']+=1;parts[-1]['xlsx_data_rows']+=1
                    handle.flush();os.fsync(handle.fileno())
                finally:
                    if handle is not None:handle.close()
                if total!=count:raise SnapshotIntegrityError('Complete prototype CSV/XLSX count mismatch')
                source=data.raw_names.get(name)
                if name in ('volumes','volume_sources','class_summary',*data.comparison_names):source='events'
                if name=='class_summary' and data.unconfigured:source='review_selections'
                if name in ('turning_summary','turning_class_summary'):source='turning_events'
                entry=data.reader.entries[source] if source else None
                table_manifest.append({'name':name,'source_table':source,'source_rows':count,
                    'source_population_rows':entry['rows'] if entry else count,'source_sha256':entry['sha256'] if entry else None,
                    'columns':output_columns,'parts':parts})
                if len(canonical(table_manifest))>4*1024*1024:raise ValueError('Prototype table manifest exceeds4MiB')
            workbook.save(temporary/'study.xlsx');workbook=None
            _prototype_diagram(temporary/'turning-diagram.svg',data)
            _prototype_pdf(temporary/'report.pdf',study,evaluation,data)
            for name,value in [('study.json',study),('evaluation.json',evaluation),('reconciliation.json',data.summary),
                ('comparison-policy.json',study['day_comparison']),('narrative.json',study['narrative'])]:
                durable_json(temporary/name,value)
            shutil.copyfile(data.reader.directory/'manifest.json',temporary/'snapshot-manifest.json')
            if file_hash(temporary/'snapshot-manifest.json')!=data.snapshot['manifest_sha256']:raise SnapshotIntegrityError('Frozen manifest changed')
            def target(name):
                files=[part['name'] for part in next(row for row in table_manifest if row['name']==name)['parts']]
                return files[0] if len(files)==1 else files
            outputs={'counts':target('volumes'),'classes':target('class_summary'),'turns':target('turning_summary'),
                'turning_diagram':'turning-diagram.svg','peaks':target('peak_eligibility'),
                'day_comparison':target('comparison_summary'),'coverage':target('coverage_results'),
                'narrative':target('narrative'),'pdf':'report.pdf','editable':'study.xlsx'}
            files=[]
            for path in sorted(temporary.iterdir()):
                with path.open('r+b') as handle:os.fsync(handle.fileno())
                files.append({'name':path.name,'bytes':path.stat().st_size,'sha256':file_hash(path)})
            if len(files)>10000:raise ValueError('Prototype file inventory exceeds10000')
            names={row['name'] for row in files}
            if any(item not in names for value in outputs.values() for item in (value if isinstance(value,list) else [value])):
                raise SnapshotIntegrityError('Prototype logical output missing generated member')
            manifest={'schema_version':2,'report_type':PROTOTYPE_PROFILE,'study_id':study['study_id'],'revision':study['revision'],
                'state':'prototype_draft','field_acceptance':False,'test_only':True,**{key:value for key,value in bindings.items() if key not in ('field_accepted',)},
                'profile':copy.deepcopy(study['prototype_profile']),'run_sha256':digest(data.run),'run':copy.deepcopy(data.run),
                'evaluation_sha256':digest(evaluation),'data_kind':study['data_kind'],'source':'read_only_postgres_snapshot',
                'created_at':datetime.now(timezone.utc).isoformat(),'files':files,'tables':table_manifest,
                'reconciliation':data.summary,'prototype_outputs':outputs,
                'cell_encoding':copy.deepcopy(PROTOTYPE_CELL_ENCODING),'limitations':prototype_limitations(data.run)}
            if data.run['version']==2:
                manifest['live_source']=live_source_provenance(data.run)
            durable_json(temporary/'manifest.json',manifest)
        check_cancelled()
        if destination.exists():raise FileExistsError('Package destination already exists')
        os.rename(temporary,destination)
        return manifest
    except BaseException:
        if workbook is not None:
            for sheet in workbook.worksheets:
                if not sheet.closed:sheet.close()
            workbook.close()
        if temporary.exists():shutil.rmtree(temporary)
        raise
