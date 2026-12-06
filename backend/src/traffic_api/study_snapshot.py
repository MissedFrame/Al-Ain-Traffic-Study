"""Bounded single-transaction read-only PostgreSQL study snapshot.

Passage events and turning events have different grains and remain separate.
Generic detector labels are never converted into LV/MV/HV/MC.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from collections import Counter
from zoneinfo import ZoneInfo
from uuid import UUID
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from traffic_api.models import (Camera, Site, PassageEvent, TurningEvent,
    StudyAssessment, CurrentStudyAssessment, CountingLine, TurningConfiguration,
    AnalysisSession, ModelVersion, PassageCoverageBucket, TurningCoverageBucket, SpeedMeasurement)
from traffic_api.study_recording import aware
from study_tools.contracts import digest
from traffic_api.turning_intervals import build_intervals, day_bounds

LIMIT = 10000


def _inline_snapshot_events(document, session_factory):
    selection = document['source_selection']
    empty = {'events': [], 'turning_events': [], 'assessments': [],
             'provenance': {'state':'blocked', 'authoritative':False, 'blockers':[]}}
    if not selection['camera_ids'] or not selection['start'] or not selection['end']:
        empty['provenance']['blockers'] = ['explicit_camera_and_time_selection_required']
        return empty
    if session_factory is None:
        empty['provenance']['blockers'] = ['postgres_snapshot_unavailable']
        return empty
    ids = [UUID(value) for value in selection['camera_ids']]
    start, end = aware(selection['start']), aware(selection['end'])
    if end <= start:
        raise ValueError('Snapshot interval must increase')
    if end-start > timedelta(days=31):
        raise ValueError('Select at most 31 days per read-only workbench snapshot')
    def read_bounded(db, statement):
        rows = list(db.scalars(statement.limit(LIMIT + 1)))
        if len(rows) > LIMIT:
            raise ValueError('Snapshot exceeds 10000-row bound; select a smaller interval')
        return rows
    def instant(value):
        return value.astimezone(timezone.utc).isoformat()
    try:
        with session_factory() as db:
            # Must be first statement, before any query/autobegin population.
            db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
            cameras = read_bounded(db, select(Camera).where(Camera.id.in_(ids)).order_by(Camera.id))
            if len(cameras) != len(ids):
                raise ValueError('One or more selected cameras do not exist')
            sites = read_bounded(db, select(Site).where(Site.id.in_({camera.site_id for camera in cameras})))
            passages = read_bounded(db, select(PassageEvent).where(PassageEvent.camera_id.in_(ids),
                PassageEvent.crossed_at >= start, PassageEvent.crossed_at < end).order_by(PassageEvent.crossed_at, PassageEvent.id))
            turns = read_bounded(db, select(TurningEvent).where(TurningEvent.camera_id.in_(ids),
                TurningEvent.entered_at >= start, TurningEvent.entered_at < end).order_by(TurningEvent.entered_at, TurningEvent.id))
            track_ids = {row.track_id for row in passages} | {row.track_id for row in turns}
            current = read_bounded(db, select(CurrentStudyAssessment).where(CurrentStudyAssessment.track_id.in_(track_ids))) if track_ids else []
            assessment_ids = {row.event_id for row in current}
            assessments = read_bounded(db, select(StudyAssessment).where(StudyAssessment.event_id.in_(assessment_ids))) if assessment_ids else []
            by_event = {row.event_id:row for row in assessments}
            class_by_track = {row.track_id:by_event[row.event_id].study_class for row in current
                if row.event_id in by_event and by_event[row.event_id].assessment_status == 'classified'}
            events = [{'id':str(row.id), 'occurred_at':instant(row.crossed_at),
                'session_id':str(row.session_id), 'camera_id':str(row.camera_id), 'track_id':str(row.track_id),
                'line_id':str(row.line_id), 'source_track_id':row.source_track_id,
                'observed_label':row.observed_label, 'route':None,
                'study_class':class_by_track.get(row.track_id), 'reference_id':None,
                'context_sha256':row.context_sha256} for row in passages]
            turn_events = [{'id':str(row.id), 'occurred_at':instant(row.entered_at),
                'exited_at':instant(row.exited_at), 'session_id':str(row.session_id),
                'camera_id':str(row.camera_id), 'track_id':str(row.track_id),
                'configuration_id':str(row.configuration_id), 'source_track_id':row.source_track_id,
                'route':f'{row.from_approach}:{row.turn}:{row.to_approach}',
                'from_approach':row.from_approach, 'to_approach':row.to_approach, 'turn':row.turn,
                'observed_label':row.observed_label, 'study_class':class_by_track.get(row.track_id),
                'reference_id':None, 'config_sha256':row.config_sha256} for row in turns]
            assessment_rows = [{'id':str(row.event_id), 'session_id':str(row.session_id),
                'camera_id':str(row.camera_id), 'source_track_id':row.source_track_id,
                'assessment_status':row.assessment_status, 'study_class':row.study_class,
                'payload_sha256':row.payload_sha256, 'completed_at':instant(row.completed_at),
                'bundle_id':row.payload.get('bundle_id'), 'taxonomy_version':row.payload.get('taxonomy_version')}
                for row in assessments]
            lines = read_bounded(db, select(CountingLine).where(CountingLine.camera_id.in_(ids)).order_by(CountingLine.id))
            configs = read_bounded(db, select(TurningConfiguration).where(TurningConfiguration.camera_id.in_(ids)).order_by(TurningConfiguration.id))
            sessions = read_bounded(db, select(AnalysisSession).where(AnalysisSession.camera_id.in_(ids),
                AnalysisSession.started_at < end,
                (AnalysisSession.ended_at.is_(None) | (AnalysisSession.ended_at >= start))).order_by(AnalysisSession.id))
            session_ids = {row.id for row in sessions}
            model_ids = {row.model_version_id for row in sessions}
            models = read_bounded(db, select(ModelVersion).where(ModelVersion.id.in_(model_ids))) if model_ids else []
            pcoverage = read_bounded(db, select(PassageCoverageBucket).where(PassageCoverageBucket.session_id.in_(session_ids),
                PassageCoverageBucket.bucket_start >= start, PassageCoverageBucket.bucket_start < end)) if session_ids else []
            tcoverage = read_bounded(db, select(TurningCoverageBucket).where(TurningCoverageBucket.camera_id.in_(ids),
                TurningCoverageBucket.bucket_start >= start, TurningCoverageBucket.bucket_start < end))
            analyses = []; peaks = []
            for config in configs:
                zone_name = config.config.get('timezone_name', document['timezone'])
                zone = ZoneInfo(zone_name)
                day = start.astimezone(zone).date()
                last_day = (end-timedelta(microseconds=1)).astimezone(zone).date()
                if (last_day-day).days > 31 or len(configs)*((last_day-day).days+1)>100:
                    raise ValueError('Turning analysis exceeds bounded 100 configuration-days')
                while day <= last_day:
                    day_start, day_end = day_bounds(day, zone_name)
                    counts = Counter((int((row.entered_at-day_start).total_seconds()//900),
                        row.from_approach,row.to_approach,row.turn,row.observed_label)
                        for row in turns if row.configuration_id==config.id and day_start<=row.entered_at<day_end)
                    coverage = Counter()
                    for row in tcoverage:
                        # A partial selected atom cannot establish a whole eligible quarter-hour.
                        if row.configuration_id==config.id and day_start<=row.bucket_start<day_end and start<=row.bucket_start and row.bucket_start+timedelta(minutes=15)<=end:
                            coverage[int((row.bucket_start-day_start).total_seconds()//900)] += row.analysed_frames
                    analysis = build_intervals(day, zone_name, config.config['routes'],
                        [(*key,value) for key,value in counts.items()], list(coverage.items()),
                        peak_periods=config.config['peak_periods'],
                        peak_step_minutes=config.config.get('peak_step_minutes',15))
                    analyses.append({'configuration_id':str(config.id),'config_sha256':config.config_sha256,
                        'date':day.isoformat(),'timezone':zone_name,'selection_partial':start>day_start or end<day_end,
                        'result':analysis})
                    for period,peak in analysis['peaks'].items():
                        peaks.append({'configuration_id':str(config.id),'date':day.isoformat(),
                            'timezone':zone_name,**peak})
                    day += timedelta(days=1)
            provenance = {'state':'read_only_snapshot', 'authoritative':True,
                'transaction':'repeatable_read_read_only', 'selection':selection,
                'event_grain':'passage_event_not_unique_physical_vehicle',
                'turning_grain':'turning_occurrence_separate_population',
                'sites':[{'id':str(row.id),'name':row.name,'timezone':row.timezone_name} for row in sites],
                'cameras':[{'id':str(row.id),'name':row.name,'site_id':str(row.site_id)} for row in cameras],
                'counting_lines':[{'id':str(row.id),'version':row.version,'config_sha256':row.config_sha256,'config':row.config} for row in lines],
                'turning_configurations':[{'id':str(row.id),'version':row.version,'config_sha256':row.config_sha256,'config':row.config} for row in configs],
                'models':[{'id':str(row.id),'version':row.version,'weights_sha256':row.weights_sha256,'settings':row.settings} for row in models],
                'sessions':[{'id':str(row.id),'camera_id':str(row.camera_id),'model_version_id':str(row.model_version_id)} for row in sessions],
                'passage_coverage_buckets':[{'session_id':str(row.session_id),'line_id':str(row.line_id),
                    'bucket_start':instant(row.bucket_start),'frame_count':row.frame_count,
                    'first_frame_at':instant(row.first_frame_at),'last_frame_at':instant(row.last_frame_at)} for row in pcoverage],
                'turning_coverage_buckets':[{'session_id':str(row.session_id),'configuration_id':str(row.configuration_id),
                    'bucket_start':instant(row.bucket_start),'analysed_frames':row.analysed_frames} for row in tcoverage],
                'coverage_acceptance':'not_established_by_frame_buckets',
                'study_class_release_accepted':False,
                'study_class_scope':'stored_classified_assessment_predictions_only_not_accepted_study_classes',
                'blockers':['field_observation_completeness_not_independently_accepted']}
            result = {'events':events, 'turning_events':turn_events, 'assessments':assessment_rows,
                      'provenance':provenance,'turning_analysis':analyses,'peaks':peaks}
            result['provenance']['snapshot_sha256'] = digest(result)
            db.rollback()  # explicitly ends the read-only snapshot, never commits.
            return result
    except SQLAlchemyError:
        empty['provenance']['blockers'] = ['postgres_snapshot_failed']
        return empty


def snapshot_events(document, session_factory, *, project_root=None, prototype_run=None):
    """Real service uses an immutable spool; no-root callers retain bounded fixtures."""
    if document.get('schema_version')==3:
        return _prototype_snapshot_events(document,session_factory,project_root,prototype_run)
    if project_root is None:
        return _inline_snapshot_events(document,session_factory)
    from sqlalchemy import case, literal, union, func, cast, Text
    from study_tools.spool import (SpoolWriter, Summaries, RAW_COLUMNS, normalized,
        SPEED_RAW_COLUMNS, SPEED_SUMMARY_COLUMNS, SPEED_GROUP_COLUMNS, SPEED_TIME_BASIS,
        SpeedAccumulator)
    from study_tools.speed_reports import (OBSERVATION_SPEED_RAW_COLUMNS,
        SPEED_TIMING_DIAGNOSTIC_COLUMNS, OBSERVATION_SPEED_TIME_BASIS,
        UNKNOWN_SPEED_TIME_BASIS, speed_timing_diagnostic_scope)
    from study_tools.speed_timing import (verify_observation_timing, SELECTED_INSTANT, PRECISION)
    from traffic_api.live_speed import validate_measurement
    selection=document['source_selection']
    blocked={'schema_version':4,'storage':'unavailable','counts':dict.fromkeys([*RAW_COLUMNS,'speed_timing_diagnostics'],0),
        'provenance':{'state':'blocked','authoritative':False,'blockers':[]},'peaks':[]}
    if not selection['camera_ids'] or not selection['start'] or not selection['end']:
        blocked['provenance']['blockers']=['explicit_camera_and_time_selection_required'];return blocked
    if session_factory is None:
        blocked['provenance']['blockers']=['postgres_snapshot_unavailable'];return blocked
    ids=[UUID(value) for value in selection['camera_ids']]
    start,end=aware(selection['start']),aware(selection['end'])
    if end<=start: raise ValueError('Snapshot interval must increase')
    if end-start>timedelta(days=31): raise ValueError('Select at most 31 days per read-only workbench snapshot')
    writer=SpoolWriter(project_root,document,schema_version=4);summary=None;speed_summary=None
    p,t,a,c=(model.__table__.c for model in (PassageEvent,TurningEvent,StudyAssessment,CurrentStudyAssessment))
    pscope=(p.camera_id.in_(ids),p.crossed_at>=start,p.crossed_at<end)
    tscope=(t.camera_id.in_(ids),t.entered_at>=start,t.entered_at<end)
    s=SpeedMeasurement.__table__.c
    speed_scope=(s.camera_id.in_(ids),s.observed_at.is_not(None),s.observed_at>=start,s.observed_at<end)
    diagnostic_scope=(s.camera_id.in_(ids),s.observed_at.is_(None),s.observation_timing.is_(None),
        s.observation_timing_sha256.is_(None),s.created_at>=start,s.created_at<end)
    scoped_tracks=union(select(p.track_id).where(*pscope),select(t.track_id).where(*tscope)).subquery()
    def stream(db,statement):
        result=db.execute(statement.execution_options(stream_results=True,yield_per=512)).mappings()
        try:
            for row in result: yield dict(row)
        finally: result.close()
    def metadata(db,name,model,columns,where,order):
        table=model.__table__
        for column in set(columns)&{'config','settings'}:
            size=db.scalar(select(func.max(func.octet_length(cast(table.c[column],Text)))).where(*where))
            if size is not None and size>65536:raise ValueError('Snapshot configuration/model JSON exceeds 64 KiB metadata-row technical bound')
        return writer.write(name,columns,stream(db,select(*(table.c[key] for key in columns)).where(*where).order_by(*(table.c[key] for key in order))),order)
    try:
        summary=Summaries(writer.path/'aggregation.sqlite',document['timezone'])
        speed_summary=SpeedAccumulator(writer.path/'speed.sqlite',time_basis=OBSERVATION_SPEED_TIME_BASIS)
        with session_factory() as db:
            try:
                db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
                cameras=list(stream(db,select(Camera.id,Camera.site_id).where(Camera.id.in_(ids)).order_by(Camera.id)))
                if len(cameras)!=len(ids): raise ValueError('One or more selected cameras do not exist')
                metadata(db,'cameras',Camera,['id','name','site_id'],[Camera.id.in_(ids)],['id'])
                metadata(db,'sites',Site,['id','name','timezone_name'],[Site.id.in_({row['site_id'] for row in cameras})],['id'])
                metadata(db,'counting_lines',CountingLine,['id','version','config_sha256','config'],[CountingLine.camera_id.in_(ids)],['id'])
                # Configuration population is bounded before materialization, independent of event count.
                config_size=db.scalar(select(func.max(func.octet_length(cast(TurningConfiguration.config,Text)))).where(TurningConfiguration.camera_id.in_(ids)))
                if config_size is not None and config_size>65536:raise ValueError('Snapshot configuration/model JSON exceeds 64 KiB metadata-row technical bound')
                configs=list(stream(db,select(TurningConfiguration.id,TurningConfiguration.config_sha256,TurningConfiguration.config,TurningConfiguration.version)
                    .where(TurningConfiguration.camera_id.in_(ids)).order_by(TurningConfiguration.id).limit(101)))
                if len(configs)>100: raise ValueError('Turning analysis exceeds bounded 100 configuration-days')
                config_days=[]
                for config in configs:
                    zone_name=config['config'].get('timezone_name',document['timezone']);zone=ZoneInfo(zone_name)
                    day=start.astimezone(zone).date();last=(end-timedelta(microseconds=1)).astimezone(zone).date()
                    while day<=last:
                        config_days.append((config,day,zone_name))
                        if len(config_days)>100: raise ValueError('Turning analysis exceeds bounded 100 configuration-days')
                        day+=timedelta(days=1)
                writer.write('turning_configurations',['id','version','config_sha256','config'],configs,['id'])
                # Both known observation rows and separate ingestion diagnostics may
                # refer to sessions outside frame wall-clock overlap.
                speed_sessions=union(select(s.session_id).where(*speed_scope),
                    select(s.session_id).where(*diagnostic_scope))
                overlap=(AnalysisSession.started_at<end)&(AnalysisSession.ended_at.is_(None)|(AnalysisSession.ended_at>=start))
                session_scope=(AnalysisSession.camera_id.in_(ids),overlap|AnalysisSession.id.in_(speed_sessions))
                metadata(db,'sessions',AnalysisSession,['id','camera_id','model_version_id','started_at','ended_at'],session_scope,['id'])
                selected_sessions=select(AnalysisSession.id).where(*session_scope)
                metadata(db,'models',ModelVersion,['id','version','weights_sha256','settings'],
                    [ModelVersion.id.in_(select(AnalysisSession.model_version_id).where(*session_scope))],['id'])
                klass=case((a.assessment_status=='classified',a.study_class),else_=None).label('study_class')
                projection=CurrentStudyAssessment.__table__.join(StudyAssessment.__table__,c.event_id==a.event_id)
                pselect=select(p.id,p.crossed_at.label('occurred_at'),p.session_id,p.camera_id,p.track_id,p.line_id,p.source_track_id,
                    p.direction,CountingLine.version.label('line_version'),CountingLine.config_sha256.label('line_config_sha256'),
                    p.observed_label,literal(None).label('route'),klass,literal(None).label('reference_id'),p.context_sha256)
                pselect=pselect.select_from(PassageEvent.__table__.join(CountingLine.__table__,p.line_id==CountingLine.id).outerjoin(projection,p.track_id==c.track_id)).where(*pscope).order_by(p.id)
                def passages():
                    for raw in stream(db,pselect):
                        row=normalized(raw);summary.event(row);yield row
                writer.write('events',RAW_COLUMNS['events'],passages(),['id'])
                tselect=select(t.id,t.entered_at.label('occurred_at'),t.exited_at,t.session_id,t.camera_id,t.track_id,t.configuration_id,t.source_track_id,
                    (t.from_approach+':'+t.turn+':'+t.to_approach).label('route'),t.from_approach,t.to_approach,t.turn,t.observed_label,klass,
                    literal(None).label('reference_id'),t.config_sha256).select_from(TurningEvent.__table__.outerjoin(projection,t.track_id==c.track_id)).where(*tscope).order_by(t.id)
                def turns():
                    for raw in stream(db,tselect):
                        row=normalized(raw);summary.turn(row);yield row
                writer.write('turning_events',RAW_COLUMNS['turning_events'],turns(),['id'])
                def speed_rows():
                    for raw in stream(db,select(*(s[key] for key in OBSERVATION_SPEED_RAW_COLUMNS if key in s)).where(*speed_scope).order_by(s.id)):
                        row=normalized(raw)
                        validate_measurement(row['evidence'],camera_id=row['camera_id'],session_id=row['session_id'])
                        timing=verify_observation_timing(row['evidence'],raw['observed_at'],
                            row['observation_timing'],row['observation_timing_sha256'])
                        if timing is None:raise ValueError('Observation-selected speed lacks timing evidence')
                        row.update(timing)
                        row.update(time_basis=OBSERVATION_SPEED_TIME_BASIS,test_only=True,field_accepted=False)
                        # Writer validates projection/evidence bindings before each row is retained.
                        from study_tools.spool import validate_row
                        validate_row('speed_measurements',row,OBSERVATION_SPEED_RAW_COLUMNS,schema_version=4)
                        speed_summary.add(row);yield row
                writer.write('speed_measurements',OBSERVATION_SPEED_RAW_COLUMNS,speed_rows(),['id'])
                def diagnostic_rows():
                    for raw in stream(db,select(*(s[key] for key in SPEED_TIMING_DIAGNOSTIC_COLUMNS if key in s)).where(*diagnostic_scope).order_by(s.id)):
                        row=normalized(raw)
                        validate_measurement(row['evidence'],camera_id=row['camera_id'],session_id=row['session_id'])
                        verify_observation_timing(row['evidence'],row['observed_at'],row['observation_timing'],row['observation_timing_sha256'])
                        row.update(time_basis=UNKNOWN_SPEED_TIME_BASIS,timing_reason='observation_mapping_not_retained',test_only=True,field_accepted=False)
                        from study_tools.spool import validate_row
                        validate_row('speed_timing_diagnostics',row,SPEED_TIMING_DIAGNOSTIC_COLUMNS,schema_version=4)
                        yield row
                writer.write('speed_timing_diagnostics',SPEED_TIMING_DIAGNOSTIC_COLUMNS,diagnostic_rows(),['id'])
                writer.write('speed_summary',SPEED_SUMMARY_COLUMNS,speed_summary.rows(),SPEED_GROUP_COLUMNS)
                assessment_select=select(a.event_id.label('id'),a.session_id,a.camera_id,a.source_track_id,a.assessment_status,a.study_class,a.payload_sha256,
                    a.completed_at,a.payload['bundle_id'].astext.label('bundle_id'),a.payload['taxonomy_version'].astext.label('taxonomy_version'))\
                    .select_from(StudyAssessment.__table__.join(CurrentStudyAssessment.__table__,a.event_id==c.event_id))\
                    .where(c.track_id.in_(select(scoped_tracks.c.track_id))).order_by(a.event_id)
                writer.write('assessments',RAW_COLUMNS['assessments'],stream(db,assessment_select),['id'])
                metadata(db,'passage_coverage_buckets',PassageCoverageBucket,
                    ['session_id','line_id','bucket_start','frame_count','first_frame_at','last_frame_at'],
                    [PassageCoverageBucket.session_id.in_(selected_sessions),PassageCoverageBucket.bucket_start>=start,PassageCoverageBucket.bucket_start<end],
                    ['session_id','line_id','bucket_start'])
                tc=TurningCoverageBucket.__table__.c
                def coverage():
                    for raw in stream(db,select(tc.session_id,tc.configuration_id,tc.bucket_start,tc.analysed_frames)
                        .where(tc.camera_id.in_(ids),tc.bucket_start>=start,tc.bucket_start<end).order_by(tc.session_id,tc.configuration_id,tc.bucket_start)):
                        row=normalized(raw);summary.coverage(row,start,end);yield row
                writer.write('turning_coverage_buckets',['session_id','configuration_id','bucket_start','analysed_frames'],coverage(),['session_id','configuration_id','bucket_start'])
                peaks=[]
                def analyses():
                    for config,day,zone_name in config_days:
                        day_start,day_end=day_bounds(day,zone_name);stamp=day_start.timestamp()
                        counts=summary.db.execute('SELECT CAST((at-?)/900 AS INTEGER),origin,destination,turn,label,COUNT(*) FROM turns WHERE config=? AND at>=? AND at<? GROUP BY 1,2,3,4,5',(stamp,str(config['id']),stamp,day_end.timestamp()))
                        coverage=summary.db.execute('SELECT CAST((at-?)/900 AS INTEGER),SUM(n) FROM coverage WHERE config=? AND at>=? AND at<? GROUP BY 1',(stamp,str(config['id']),stamp,day_end.timestamp()))
                        result=build_intervals(day,zone_name,config['config']['routes'],counts,coverage,
                            peak_periods=config['config']['peak_periods'],peak_step_minutes=config['config'].get('peak_step_minutes',15))
                        for peak in result['peaks'].values():
                            peaks.append({'configuration_id':str(config['id']),'date':day.isoformat(),'timezone':zone_name,**peak})
                        yield {'configuration_id':str(config['id']),'date':day.isoformat(),'timezone':zone_name,
                            'config_sha256':config['config_sha256'],'selection_partial':start>day_start or end<day_end,'result':result}
                writer.write('turning_analysis',['configuration_id','date','timezone','config_sha256','selection_partial','result'],analyses(),['configuration_id','date'])
                provenance={'state':'read_only_snapshot','authoritative':True,'transaction':'repeatable_read_read_only','selection':selection,
                    'event_grain':'passage_event_not_unique_physical_vehicle','turning_grain':'turning_occurrence_separate_population',
                    'speed_time_basis':OBSERVATION_SPEED_TIME_BASIS,'speed_grain':'completed_vehicle_traversal_separate_populations',
                    'speed_selected_instant':SELECTED_INSTANT,'speed_timing_precision':PRECISION,
                    'speed_timing_diagnostic_scope':speed_timing_diagnostic_scope(selection),
                    'coverage_acceptance':'not_established_by_frame_buckets','study_class_release_accepted':False,
                    'study_class_scope':'stored_classified_assessment_predictions_only_not_accepted_study_classes',
                    'blockers':['field_observation_completeness_not_independently_accepted']}
                summary.close();summary=None;(writer.path/'aggregation.sqlite').unlink()
                speed_summary.close();speed_summary=None;(writer.path/'speed.sqlite').unlink()
                return writer.publish(provenance,peaks)
            finally: db.rollback()
    except SQLAlchemyError:
        blocked['provenance']['blockers']=['postgres_snapshot_failed'];return blocked
    finally:
        if summary is not None: summary.close()
        if speed_summary is not None:speed_summary.close()
        writer.abort()


def _imported_track_ids(camera_id, session_id, model_id, start, end):
    """Storage already excludes tentative motion tracks from the persisted population."""
    from sqlalchemy import func
    from traffic_api.models import VehicleTrack
    v = VehicleTrack.__table__.c
    return select(v.id.label('track_id')).where(
        v.camera_id == camera_id, v.session_id == session_id, v.model_version_id == model_id,
        v.source_track_id > 0, v.started_at < end,
        func.coalesce(v.last_seen_at, v.started_at) >= start)


def _prototype_snapshot_events(document,session_factory,project_root,prototype_run):
    """Freeze occurrence-based reviews, or confirmed tracks for an unconfigured import."""
    from sqlalchemy import case, literal, union, func, cast, Text, and_, false
    from traffic_api.models import OperatorReview, VehicleTrack
    from study_tools.contracts import validate_study
    from study_tools.spool import SpoolWriter, Summaries, BASE_RAW_COLUMNS, normalized, SnapshotIntegrityError
    from study_tools.prototype_reports import (validate_run_binding, OPERATOR_REVIEW_COLUMNS,
        REVIEW_SELECTION_COLUMNS, is_unconfigured_import, live_source_provenance)
    document=validate_study(document)
    if project_root is None or session_factory is None:
        raise SnapshotIntegrityError('Prototype requires a private PostgreSQL snapshot root')
    run=validate_run_binding(prototype_run,document['prototype_profile'],document['source_selection'])
    selection=document['source_selection'];start,end=aware(selection['start']),aware(selection['end'])
    camera_id,sid=UUID(run['camera_id']),UUID(run['session_id'])
    imported=is_unconfigured_import(run)
    p,t,r,v=(model.__table__.c for model in (PassageEvent,TurningEvent,OperatorReview,VehicleTrack))
    pscope=(p.camera_id==camera_id,p.session_id==sid,p.crossed_at>=start,p.crossed_at<end)
    tscope=(t.camera_id==camera_id,t.session_id==sid,t.entered_at>=start,t.entered_at<end)
    line_scope=(CountingLine.camera_id==camera_id,)
    configuration_scope=(TurningConfiguration.camera_id==camera_id,)
    geometry_scope=(false(),) if imported else ()
    if imported:
        tracks=_imported_track_ids(camera_id,sid,UUID(run['model_id']),start,end).subquery()
    else:
        tracks=union(select(p.track_id).where(*pscope),select(t.track_id).where(*tscope)).subquery()
    heads=select(r.track_id,func.max(r.review_revision).label('revision')).where(r.track_id.in_(select(tracks.c.track_id))).group_by(r.track_id).subquery()
    latest=select(*(r[key] for key in OPERATOR_REVIEW_COLUMNS)).select_from(OperatorReview.__table__.join(heads,
        and_(r.track_id==heads.c.track_id,r.review_revision==heads.c.revision))).subquery()
    klass=case((latest.c.status=='assigned',latest.c.study_class),else_=None).label('study_class')
    writer=SpoolWriter(project_root,document,schema_version=5);summary=None
    def stream(db,statement):
        result=db.execute(statement.execution_options(stream_results=True,yield_per=512)).mappings()
        try:
            for row in result:yield dict(row)
        finally:result.close()
    def metadata(db,name,model,columns,where,order):
        table=model.__table__
        for column in set(columns)&{'config','settings'}:
            size=db.scalar(select(func.max(func.octet_length(cast(table.c[column],Text)))).where(*where))
            if size is not None and size>65536:raise ValueError('Prototype metadata JSON exceeds64KiB')
        return writer.write(name,columns,stream(db,select(*(table.c[key] for key in columns)).where(*where).order_by(*(table.c[key] for key in order))),order)
    try:
        summary=Summaries(writer.path/'aggregation.sqlite',document['timezone'])
        with session_factory() as db:
            try:
                db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
                session=db.execute(select(AnalysisSession.camera_id,AnalysisSession.model_version_id).where(AnalysisSession.id==sid)).first()
                if session is None or str(session.camera_id)!=run['camera_id'] or str(session.model_version_id)!=run['model_id']:
                    raise SnapshotIntegrityError('Prototype run session/model identity changed')
                if run['version']==2:
                    closed=db.execute(select(AnalysisSession.ended_at,AnalysisSession.last_frame_id)
                        .where(AnalysisSession.id==sid)).first()
                    if closed is None or closed.ended_at is None or closed.last_frame_id!=run['accepted_frames']:
                        raise SnapshotIntegrityError('Live report requires the closed session and exact accepted-frame watermark')
                weights=db.scalar(select(ModelVersion.weights_sha256).where(ModelVersion.id==UUID(run['model_id'])))
                if weights!=run['model_sha256']:raise SnapshotIntegrityError('Prototype run model hash changed')
                cameras=list(stream(db,select(Camera.id,Camera.site_id).where(Camera.id==camera_id)))
                if len(cameras)!=1:raise SnapshotIntegrityError('Prototype run camera is absent')
                metadata(db,'cameras',Camera,['id','name','site_id'],[Camera.id==camera_id],['id'])
                metadata(db,'sites',Site,['id','name','timezone_name'],[Site.id==cameras[0]['site_id']],['id'])
                metadata(db,'sessions',AnalysisSession,['id','camera_id','model_version_id','started_at','ended_at'],[AnalysisSession.id==sid],['id'])
                metadata(db,'models',ModelVersion,['id','version','weights_sha256','settings'],[ModelVersion.id==UUID(run['model_id'])],['id'])
                metadata(db,'counting_lines',CountingLine,['id','version','config_sha256','config'],line_scope+geometry_scope,['id'])
                config_size=db.scalar(select(func.max(func.octet_length(cast(TurningConfiguration.config,Text)))).where(*configuration_scope,*geometry_scope))
                if config_size is not None and config_size>65536:raise ValueError('Prototype turning config exceeds64KiB')
                configs=list(stream(db,select(TurningConfiguration.id,TurningConfiguration.version,TurningConfiguration.config_sha256,TurningConfiguration.config)
                    .where(*configuration_scope,*geometry_scope).order_by(TurningConfiguration.id).limit(101)))
                if len(configs)>100:raise ValueError('Prototype exceeds100configuration-days')
                writer.write('turning_configurations',['id','version','config_sha256','config'],configs,['id'])
                def reviews():
                    for raw in stream(db,select(latest).order_by(latest.c.track_id)):
                        row=normalized(raw)
                        row['recorded_at']=aware(row['recorded_at']).isoformat(timespec='microseconds').replace('+00:00','Z')
                        yield row
                writer.write('operator_reviews',OPERATOR_REVIEW_COLUMNS,reviews(),['track_id'])
                selection_query=select(v.id.label('track_id'),v.camera_id,v.session_id,v.source_track_id,
                    latest.c.operation_id,latest.c.review_revision,klass,
                    func.coalesce(latest.c.status,literal('unreviewed')).label('status'))\
                    .select_from(VehicleTrack.__table__.outerjoin(latest,v.id==latest.c.track_id))\
                    .where(v.id.in_(select(tracks.c.track_id)),v.camera_id==camera_id,v.session_id==sid).order_by(v.id)
                selection_entry=writer.write('review_selections',REVIEW_SELECTION_COLUMNS,stream(db,selection_query),['track_id'])
                # Same canonical JSONL bytes as the public streaming cut function.
                cut=selection_entry['sha256']
                expected=document['prototype_profile']['expected_review_selection_sha256']
                if expected is not None and expected!=cut:raise SnapshotIntegrityError('Review selection changed; preview and save a new cut')
                pquery=select(p.id,p.crossed_at.label('occurred_at'),p.session_id,p.camera_id,p.track_id,p.line_id,p.source_track_id,
                    p.direction,CountingLine.version.label('line_version'),CountingLine.config_sha256.label('line_config_sha256'),
                    p.observed_label,literal(None).label('route'),klass,literal(None).label('reference_id'),p.context_sha256)\
                    .select_from(PassageEvent.__table__.join(CountingLine.__table__,p.line_id==CountingLine.id).outerjoin(latest,p.track_id==latest.c.track_id)).where(*pscope,*geometry_scope).order_by(p.id)
                def passages():
                    for raw in stream(db,pquery):
                        row=normalized(raw);summary.event(row);yield row
                writer.write('events',BASE_RAW_COLUMNS['events'],passages(),['id'])
                tquery=select(t.id,t.entered_at.label('occurred_at'),t.exited_at,t.session_id,t.camera_id,t.track_id,t.configuration_id,t.source_track_id,
                    (t.from_approach+':'+t.turn+':'+t.to_approach).label('route'),t.from_approach,t.to_approach,t.turn,t.observed_label,klass,
                    literal(None).label('reference_id'),t.config_sha256).select_from(TurningEvent.__table__.outerjoin(latest,t.track_id==latest.c.track_id)).where(*tscope,*geometry_scope).order_by(t.id)
                def turns():
                    for raw in stream(db,tquery):
                        row=normalized(raw);summary.turn(row);yield row
                writer.write('turning_events',BASE_RAW_COLUMNS['turning_events'],turns(),['id'])
                a,c=StudyAssessment.__table__.c,CurrentStudyAssessment.__table__.c
                assessment_query=select(a.event_id.label('id'),a.session_id,a.camera_id,a.source_track_id,a.assessment_status,a.study_class,a.payload_sha256,
                    a.completed_at,a.payload['bundle_id'].astext.label('bundle_id'),a.payload['taxonomy_version'].astext.label('taxonomy_version'))\
                    .select_from(StudyAssessment.__table__.join(CurrentStudyAssessment.__table__,a.event_id==c.event_id))\
                    .where(c.track_id.in_(select(tracks.c.track_id))).order_by(a.event_id)
                writer.write('assessments',BASE_RAW_COLUMNS['assessments'],stream(db,assessment_query),['id'])
                metadata(db,'passage_coverage_buckets',PassageCoverageBucket,['session_id','line_id','bucket_start','frame_count','first_frame_at','last_frame_at'],
                    (PassageCoverageBucket.session_id==sid,PassageCoverageBucket.bucket_start>=start,PassageCoverageBucket.bucket_start<end)+geometry_scope,['session_id','line_id','bucket_start'])
                tc=TurningCoverageBucket.__table__.c
                def coverage():
                    for raw in stream(db,select(tc.session_id,tc.configuration_id,tc.bucket_start,tc.analysed_frames)
                        .where(tc.camera_id==camera_id,tc.session_id==sid,tc.bucket_start>=start,tc.bucket_start<end,*geometry_scope).order_by(tc.session_id,tc.configuration_id,tc.bucket_start)):
                        row=normalized(raw);summary.coverage(row,start,end);yield row
                writer.write('turning_coverage_buckets',['session_id','configuration_id','bucket_start','analysed_frames'],coverage(),['session_id','configuration_id','bucket_start'])
                config_days=[]
                for config in configs:
                    zone_name=config['config'].get('timezone_name',document['timezone']);zone=ZoneInfo(zone_name)
                    day=start.astimezone(zone).date();last=(end-timedelta(microseconds=1)).astimezone(zone).date()
                    while day<=last:
                        config_days.append((config,day,zone_name))
                        if len(config_days)>100:raise ValueError('Prototype exceeds100configuration-days')
                        day+=timedelta(days=1)
                peaks=[]
                def analyses():
                    for config,day,zone_name in config_days:
                        day_start,day_end=day_bounds(day,zone_name);stamp=day_start.timestamp()
                        counts=summary.db.execute('SELECT CAST((at-?)/900 AS INTEGER),origin,destination,turn,label,COUNT(*) FROM turns WHERE config=? AND at>=? AND at<? GROUP BY 1,2,3,4,5',(stamp,str(config['id']),stamp,day_end.timestamp()))
                        coverage_rows=summary.db.execute('SELECT CAST((at-?)/900 AS INTEGER),SUM(n) FROM coverage WHERE config=? AND at>=? AND at<? GROUP BY 1',(stamp,str(config['id']),stamp,day_end.timestamp()))
                        result=build_intervals(day,zone_name,config['config']['routes'],counts,coverage_rows,
                            peak_periods=config['config']['peak_periods'],peak_step_minutes=config['config'].get('peak_step_minutes',15))
                        for peak in result['peaks'].values():peaks.append({'configuration_id':str(config['id']),'date':day.isoformat(),'timezone':zone_name,**peak})
                        yield {'configuration_id':str(config['id']),'date':day.isoformat(),'timezone':zone_name,'config_sha256':config['config_sha256'],
                            'selection_partial':start>day_start or end<day_end,'result':result}
                writer.write('turning_analysis',['configuration_id','date','timezone','config_sha256','selection_partial','result'],analyses(),['configuration_id','date'])
                provenance={'state':'read_only_snapshot','authoritative':True,'transaction':'repeatable_read_read_only','selection':selection,
                    'run':run,'profile_sha256':digest(document['prototype_profile']),'narrative_sha256':digest(document['narrative']),
                    'review_selection_sha256':cut,'event_grain':'passage_event_not_unique_physical_vehicle',
                    'turning_grain':'turning_occurrence_separate_population','study_class_scope':'attributed_operator_review_not_ground_truth',
                    'coverage_acceptance':'not_established_by_frame_buckets','blockers':['field_observation_completeness_not_independently_accepted']}
                if run['version']==2:
                    provenance['live_source']=live_source_provenance(run)
                if imported:
                    provenance['movement_geometry']='unconfigured'
                    provenance['review_selection_grain']='confirmed_imported_recording_tracks'
                summary.close();summary=None;(writer.path/'aggregation.sqlite').unlink()
                return writer.publish(provenance,peaks)
            finally:db.rollback()
    except SQLAlchemyError:
        raise SnapshotIntegrityError('Prototype PostgreSQL snapshot unavailable') from None
    finally:
        if summary is not None:summary.close()
        writer.abort()
