"""Source-bound descriptive day-type comparisons; never full-day certification.

Schema1 studies are unconfigured. This module consumes only explicitly configured
schema2 studies and retained passage events; no tracks/turns or inferred calendar.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, time, timedelta
import hashlib
import math
import re
import sqlite3
from zoneinfo import ZoneInfo

from .contracts import canonical, digest, aware, MAX_ROWS
from .spool import SOURCE_COLUMNS, BASE_RAW_COLUMNS, validate_row, check_cancelled, SnapshotIntegrityError

TABLE_NAMES = ('comparison_daily','comparison_summary','comparison_status')
BINDING_COLUMNS = ['comparison_schema_version','policy_sha256','timezone','snapshot_id',
                   'snapshot_sha256','input_sha256','selection_start_inclusive',
                   'selection_end_exclusive','raw_events_sha256','raw_event_count']
DAILY_COLUMNS = ['source_index','source_group',*SOURCE_COLUMNS,'local_date','day_kind',
                 'observed_passages','excluded','exclusion_reason','selection_boundary_partial','coverage']
SUMMARY_COLUMNS = ['source_index','source_group',*SOURCE_COLUMNS,'day_kind','contributing_dates',
    'contributing_date_count','observed_passages','mean_observed_passages_per_contributing_date',
    'selected_local_dates','unrepresented_local_dates','excluded_local_dates','selected_passages',
    'included_passages','excluded_passages','verified_full_day_count','coverage','status',
    'absolute_difference','relative_change_ratio','relative_change_percent','comparison_reason']
STATUS_COLUMNS = ['state','reason','policy_version','weekday_iso_days','weekend_iso_days',
    'configured_excluded_date_count','configured_excluded_local_dates_in_selection','selected_local_dates',
    'source_count','selected_passage_events','included_passage_events','excluded_passage_events',
    'source_date_rows','verified_full_day_count','coverage','field_accepted','mean_definition','comparison_direction',
    'relative_reference','limitations']
COLUMNS = dict(zip(TABLE_NAMES,(DAILY_COLUMNS,SUMMARY_COLUMNS,STATUS_COLUMNS)))


def validate_policy(policy):
    expected={'schema_version','weekday_iso_days','weekend_iso_days','excluded_local_dates'}
    if type(policy) is not dict or set(policy)!=expected:
        raise ValueError('Day comparison requires the exact versioned policy fields')
    if type(policy['schema_version']) is not int or policy['schema_version']!=1:
        raise ValueError('Unsupported day comparison policy version')
    for name in ('weekday_iso_days','weekend_iso_days'):
        values=policy[name]
        if (type(values) is not list or not values or len(values)>7
                or any(type(value) is not int or not 1<=value<=7 for value in values)
                or values!=sorted(set(values))):
            raise ValueError('Day membership requires sorted unique ISO integers1 through7')
    weekdays=set(policy['weekday_iso_days']);weekends=set(policy['weekend_iso_days'])
    if weekdays&weekends or weekdays|weekends!=set(range(1,8)):
        raise ValueError('Weekday/weekend memberships must be disjoint and cover all seven days')
    excluded=policy['excluded_local_dates']
    if type(excluded) is not list or len(excluded)>MAX_ROWS:
        raise ValueError('Excluded local dates exceed bounded array contract')
    for value in excluded:
        try:
            if type(value) is not str or len(value)!=10 or date.fromisoformat(value).isoformat()!=value:
                raise ValueError()
        except (TypeError,ValueError):
            raise ValueError('Excluded dates require real canonical YYYY-MM-DD dates') from None
    if excluded!=sorted(set(excluded)):
        raise ValueError('Excluded local dates must be sorted and unique')
    return copy.deepcopy(policy)


def compare_means(weekday_mean,weekend_mean):
    for value in (weekday_mean,weekend_mean):
        if value is not None and (type(value) not in (int,float) or not math.isfinite(value) or value<0):
            raise ValueError('Observed means require finite nonnegative values or null')
    if weekday_mean is None or weekend_mean is None:
        return {'absolute_difference':None,'relative_change_ratio':None,'relative_change_percent':None,
                'comparison_reason':'missing_day_type'}
    difference=weekend_mean-weekday_mean
    ratio=difference/weekday_mean if weekday_mean else None
    return {'absolute_difference':difference,'relative_change_ratio':ratio,
            'relative_change_percent':100*ratio if ratio is not None else None,
            'comparison_reason':'zero_weekday_reference' if ratio is None else 'descriptive_partial_only'}


def _bindings(study,snapshot,events_sha256,events_count):
    return {'comparison_schema_version':1,'policy_sha256':digest(study['day_comparison']),
        'timezone':study['timezone'],'snapshot_id':snapshot.get('snapshot_id'),
        'snapshot_sha256':snapshot.get('manifest_sha256'),'input_sha256':digest(study),
        'selection_start_inclusive':study['source_selection']['start'],
        'selection_end_exclusive':study['source_selection']['end'],
        'raw_events_sha256':events_sha256,'raw_event_count':events_count}


def unavailable_status(study,snapshot):
    """Configured policy without a retained authoritative population is unknown."""
    policy=validate_policy(study['day_comparison'])
    return _bindings(study,snapshot,None,None),{
        'state':'unavailable','reason':'authoritative_retained_passage_snapshot_required',
        'policy_version':1,'weekday_iso_days':policy['weekday_iso_days'],
        'weekend_iso_days':policy['weekend_iso_days'],
        'configured_excluded_date_count':len(policy['excluded_local_dates']),
        'configured_excluded_local_dates_in_selection':[], 'selected_local_dates':[],
        'source_count':None,'selected_passage_events':None,'included_passage_events':None,
        'excluded_passage_events':None,'source_date_rows':None,'verified_full_day_count':None,
        'coverage':'unknown','field_accepted':False,
        'mean_definition':'mean observed passage count per contributing date',
        'comparison_direction':'weekend minus weekday','relative_reference':'weekday descriptive mean',
        'limitations':'No retained authoritative source population; no zero counts inferred.'}


class ComparisonAccumulator:
    """Disk-backed raw-event deduplication and per-source/date accumulation.

    rows() returns data columns; bindings is added to every exported row by the
    reporter. Input bytes/count must match the retained events entry at finalize.
    """
    def __init__(self,path,study,snapshot,events_sha256,events_count):
        if type(study.get('schema_version')) is not int or study['schema_version'] not in (2,3):
            raise ValueError('Day comparison requires explicit schema2 or prototype schema3')
        self.policy=validate_policy(study['day_comparison'])
        if (snapshot.get('provenance',{}).get('authoritative') is not True
                or snapshot.get('storage')!='jsonl_spool'
                or type(snapshot.get('schema_version')) is not int
                or snapshot['schema_version'] not in ((5,) if study['schema_version']==3 else (2,3,4))
                or snapshot.get('input_sha256')!=digest(study)
                or snapshot.get('study_id')!=study['study_id'] or snapshot.get('revision')!=study['revision']):
            raise SnapshotIntegrityError('Comparison requires exact authoritative study/snapshot binding')
        if type(events_count) is not int or events_count<0 or type(events_sha256) is not str or not re.fullmatch('[0-9a-f]{64}',events_sha256):
            raise ValueError('Comparison requires retained events SHA256 and count')
        if (snapshot.get('counts',{}).get('events')!=events_count
                or type(snapshot.get('manifest_sha256')) is not str
                or not re.fullmatch('[0-9a-f]{64}',snapshot['manifest_sha256'])):
            raise SnapshotIntegrityError('Comparison events count/manifest binding is invalid')
        self.zone=ZoneInfo(study['timezone'])
        self.start=aware(study['source_selection']['start']);self.end=aware(study['source_selection']['end'])
        if self.end<=self.start or self.end-self.start>timedelta(days=31):
            raise ValueError('Comparison selection requires an ordered interval of at most31 days')
        self.camera_ids=frozenset(study['source_selection']['camera_ids'])
        first=self.start.astimezone(self.zone).date()
        last=(self.end-timedelta(microseconds=1)).astimezone(self.zone).date()
        self.selected_dates=[(first+timedelta(days=n)).isoformat() for n in range((last-first).days+1)]
        self.excluded=frozenset(self.policy['excluded_local_dates'])
        self.weekdays=frozenset(self.policy['weekday_iso_days'])
        self.bindings=_bindings(study,snapshot,events_sha256,events_count)
        self.expected_count=events_count;self.hashed=hashlib.sha256();self.seen_count=0;self.finished=False
        self.db=sqlite3.connect(path)
        try:
            self.db.execute('PRAGMA cache_size=-2048')
            self.db.execute('CREATE TABLE seen(id TEXT PRIMARY KEY)')
            self.db.execute('CREATE TABLE sources(g TEXT PRIMARY KEY,body TEXT)')
            self.db.execute('CREATE TABLE days(g TEXT,d TEXT,n INTEGER,kind TEXT,excluded INTEGER,partial INTEGER,PRIMARY KEY(g,d))')
        except BaseException:
            self.db.close();raise

    def add_event(self,row):
        if self.finished:raise ValueError('Comparison population is already frozen')
        validate_row('events',row,BASE_RAW_COLUMNS['events'])
        stamp=aware(row['occurred_at'])
        if not self.start<=stamp<self.end or row['camera_id'] not in self.camera_ids:
            raise ValueError('Retained passage is outside the frozen comparison selection')
        source={key:row[key] for key in SOURCE_COLUMNS};group=digest(source)
        local=stamp.astimezone(self.zone).date();day=local.isoformat()
        begin=datetime.combine(local,time.min,self.zone)
        end=datetime.combine(local+timedelta(days=1),time.min,self.zone)
        partial=self.start>begin or self.end<end
        try:
            self.db.execute('INSERT INTO seen VALUES(?)',(row['id'],))
        except sqlite3.IntegrityError:
            raise ValueError('Duplicate passage event identity in comparison population') from None
        self.db.execute('INSERT INTO sources VALUES(?,?) ON CONFLICT(g) DO NOTHING',(group,canonical(source).decode('utf-8')))
        self.db.execute('INSERT INTO days VALUES(?,?,?,?,?,?) ON CONFLICT(g,d) DO UPDATE SET n=n+1',
            (group,day,1,'weekday' if local.isoweekday() in self.weekdays else 'weekend',day in self.excluded,partial))
        self.hashed.update(canonical(row)+b'\n');self.seen_count+=1
        if self.seen_count>self.expected_count:raise SnapshotIntegrityError('Comparison input exceeds retained event count')
        if self.seen_count%512==0:check_cancelled()

    def finalize(self):
        if not self.finished:
            check_cancelled()
            if self.seen_count!=self.expected_count or self.hashed.hexdigest()!=self.bindings['raw_events_sha256']:
                raise SnapshotIntegrityError('Comparison input does not match retained events hash/count')
            self.finished=True
        return self

    def count(self,name):
        self.finalize()
        if name=='comparison_daily':return self.db.execute('SELECT COUNT(*) FROM days').fetchone()[0]
        if name=='comparison_summary':return 2*self.db.execute('SELECT COUNT(*) FROM sources').fetchone()[0]
        if name=='comparison_status':return 1
        raise ValueError('Unknown comparison table')

    def _daily(self):
        index=0;previous=None
        for group,body,day,n,kind,excluded,partial in self.db.execute(
                'SELECT s.g,s.body,d.d,d.n,d.kind,d.excluded,d.partial FROM sources s JOIN days d ON s.g=d.g ORDER BY s.g,d.d'):
            if group!=previous:index+=1;previous=group
            check_cancelled()
            yield {'source_index':index,'source_group':group,**json_source(body),'local_date':day,'day_kind':kind,
                'observed_passages':n,'excluded':bool(excluded),
                'exclusion_reason':'configured_excluded_local_date' if excluded else None,
                'selection_boundary_partial':bool(partial),'coverage':'not_certified'}

    def _summary(self):
        for index,(group,body) in enumerate(self.db.execute('SELECT g,body FROM sources ORDER BY g'),1):
            check_cancelled()
            days=list(self.db.execute('SELECT d,n,kind,excluded FROM days WHERE g=? ORDER BY d',(group,)))
            contributing={kind:[(d,n) for d,n,k,x in days if k==kind and not x] for kind in ('weekday','weekend')}
            means={kind:sum(n for d,n in values)/len(values) if values else None for kind,values in contributing.items()}
            comparison=compare_means(means['weekday'],means['weekend'])
            selected=sum(n for d,n,k,x in days);excluded=sum(n for d,n,k,x in days if x)
            present={d for d,n,k,x in days}
            shared={'source_index':index,'source_group':group,**json_source(body),
                'selected_local_dates':self.selected_dates,
                'unrepresented_local_dates':[d for d in self.selected_dates if d not in present],
                'excluded_local_dates':[d for d,n,k,x in days if x],
                'selected_passages':selected,'included_passages':selected-excluded,'excluded_passages':excluded,
                'verified_full_day_count':None,'coverage':'not_certified',
                'status':'descriptive_partial' if all(contributing.values()) else 'insufficient_period',**comparison}
            for kind in ('weekday','weekend'):
                values=contributing[kind]
                yield {**shared,'day_kind':kind,'contributing_dates':[d for d,n in values],
                    'contributing_date_count':len(values),'observed_passages':sum(n for d,n in values),
                    'mean_observed_passages_per_contributing_date':means[kind]}

    def _status(self):
        source_count=self.db.execute('SELECT COUNT(*) FROM sources').fetchone()[0]
        included,excluded=self.db.execute('SELECT COALESCE(SUM(CASE WHEN excluded=0 THEN n ELSE 0 END),0),COALESCE(SUM(CASE WHEN excluded=1 THEN n ELSE 0 END),0) FROM days').fetchone()
        if included+excluded!=self.expected_count:raise SnapshotIntegrityError('Comparison included/excluded population does not reconcile')
        insufficient=self.db.execute('SELECT COUNT(*) FROM sources s WHERE (SELECT COUNT(DISTINCT kind) FROM days d WHERE d.g=s.g AND d.excluded=0)<2').fetchone()[0]
        return {'state':'empty' if not source_count else 'insufficient_period' if insufficient else 'descriptive_partial',
            'reason':'no_retained_passage_events' if not source_count else 'missing_day_type' if insufficient else 'coverage_not_certified',
            'policy_version':1,'weekday_iso_days':self.policy['weekday_iso_days'],'weekend_iso_days':self.policy['weekend_iso_days'],
            'configured_excluded_date_count':len(self.excluded),
            'configured_excluded_local_dates_in_selection':[d for d in self.selected_dates if d in self.excluded],
            'selected_local_dates':self.selected_dates,'source_count':source_count,
            'selected_passage_events':self.expected_count,'included_passage_events':included,'excluded_passage_events':excluded,
            'source_date_rows':self.count('comparison_daily'),'verified_full_day_count':None,'coverage':'not_certified',
            'field_accepted':False,'mean_definition':'mean observed passage count per contributing date',
            'comparison_direction':'weekend minus weekday','relative_reference':'weekday descriptive mean',
            'limitations':'Partial/unknown observation; event-bearing dates only. Missing dates are unknown, not zero. Different partial windows may not be comparable; no full-day or representative traffic inference.'}

    def rows(self,name):
        self.finalize()
        if name=='comparison_daily':yield from self._daily()
        elif name=='comparison_summary':yield from self._summary()
        elif name=='comparison_status':yield self._status()
        else:raise ValueError('Unknown comparison table')

    def close(self):self.db.close()


def json_source(body):
    import json
    return json.loads(body)
