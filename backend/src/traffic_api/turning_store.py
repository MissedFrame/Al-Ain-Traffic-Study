"""Transaction-local checkpoints, flushed before PG commit and SQLite ack.

Only the latest state per source is retained; never a trajectory. Rollback
discards the transaction cache and the next batch reloads authoritative PG.
"""
from datetime import timedelta
from uuid import UUID,uuid4
from sqlalchemy import delete,func,or_,select
from sqlalchemy.dialects.postgresql import insert
from traffic_api.models import (AnalysisSession,TurningConfiguration,TurningSession,TurningTrackState,
                                TurningEvent,TurningCoverageBucket,VehicleTrack)
from traffic_api.passage_engine import VEHICLE_LABELS,quarter_start
from traffic_api.turning_engine import _instant,advance,config_sha256,prepare,validate_context

def capture_context(session,camera_id):
    config=session.scalar(select(TurningConfiguration).where(TurningConfiguration.camera_id==camera_id,
                                                           TurningConfiguration.enabled.is_(True)))
    if config is None:return None
    return validate_context({'version':1,'configuration_id':str(config.id),
        'config':config.config,'config_sha256':config.config_sha256})

def _cache(session):
    transaction=session.get_transaction()
    cache=session.info.get('_turning_batch')
    if cache is None or cache['transaction'] is not transaction:
        cache={'transaction':transaction,'groups':{}}
        session.info['_turning_batch']=cache
    return cache['groups']

def end_session(session,session_id):
    for (sid,_),group in _cache(session).items():
        if sid==session_id:group['states'].clear();group['closed']=True
    session.execute(delete(TurningTrackState).where(TurningTrackState.session_id==session_id))

def _group(session,event):
    sid,camera_id=UUID(event['session_id']),UUID(event['camera_id'])
    groups=_cache(session)
    existing=next((value for (bound_sid,_),value in groups.items() if bound_sid==sid),None)
    if existing is not None:
        if event['turning_context']!=existing['context'] or existing['camera_id']!=camera_id:
            raise ValueError('Turning configuration changed within an analysis session')
        return existing
    context=validate_context(event['turning_context']);cid=UUID(context['configuration_id']);cfg=context['config']
    binding=session.get(TurningSession,sid)
    if binding is None:
        config=session.get(TurningConfiguration,cid)
        if (config is None or config.camera_id!=camera_id or config.config_sha256!=context['config_sha256']
            or config_sha256(config.config)!=context['config_sha256']):
            raise ValueError('Turning snapshot does not match the bound camera/configuration')
        parent=session.get(AnalysisSession,sid)
        if parent is None or _instant(parent.started_at)!=_instant(event['timestamp']):
            raise ValueError('Turning context must be pinned on the first analysis frame')
        binding=TurningSession(session_id=sid,camera_id=camera_id,configuration_id=cid,
            config=cfg,config_sha256=context['config_sha256'],timezone_name=cfg['timezone_name'])
        session.add(binding);session.flush()
    elif (binding.camera_id!=camera_id or binding.configuration_id!=cid or binding.config!=cfg
          or binding.config_sha256!=context['config_sha256']):
        raise ValueError('Turning configuration changed within an analysis session')
    group={'session_id':sid,'camera_id':camera_id,'configuration_id':cid,'context':context,
           'binding':binding,'compiled':prepare(cfg),'states':{},'loaded':set(),'ordinals':{},
           'removed':set(),'coverage':{},'latest':None,'closed':False,'dirty':True}
    groups[(sid,cid)]=group
    return group

def apply_frame(session,event,*,tracks=None):
    if event.get('turning_context') is None:return
    if (event.get('tracking') or {}).get('algorithm') not in ('motion_v1','motion_v2'):
        raise ValueError('Turning counting requires observed confirmed motion tracks')
    group=_group(session,event)
    if group['closed']:raise ValueError('Turning observation arrived after session closure')
    sid,cid=group['session_id'],group['configuration_id'];cfg=group['compiled'].config
    timestamp=_instant(event['timestamp']);group['latest']=timestamp;group['dirty']=True
    canonical={obj['track_id']:obj for obj in event['objects']}
    objects=[obj for obj in canonical.values() if obj['label'] in VEHICLE_LABELS]
    ids=[obj['track_id'] for obj in objects]
    missing=[identity for identity in ids if identity not in group['loaded']]
    if missing:
        old=session.scalars(select(TurningTrackState).where(TurningTrackState.session_id==sid,
            TurningTrackState.configuration_id==cid,TurningTrackState.source_track_id.in_(missing))).all()
        for row in old:
            group['states'][row.source_track_id]={'state':row.state,'track_id':row.track_id,'last_seen_at':row.last_seen_at}
            group['ordinals'][row.source_track_id]=row.state['ordinal']
        without=[identity for identity in missing if identity not in group['states']]
        if without:
            group['ordinals'].update(dict(session.execute(select(TurningEvent.source_track_id,func.max(TurningEvent.occurrence_index))
                .where(TurningEvent.session_id==sid,TurningEvent.configuration_id==cid,
                       TurningEvent.source_track_id.in_(without)).group_by(TurningEvent.source_track_id)).all()))
        group['loaded'].update(missing)
    if tracks is None:
        rows=session.scalars(select(VehicleTrack).where(VehicleTrack.session_id==sid,
            VehicleTrack.source_track_id.in_(ids))).all() if ids else []
        tracks={row.source_track_id:row for row in rows}
    bucket=quarter_start(timestamp,cfg['timezone_name'])
    group['coverage'][bucket]=group['coverage'].get(bucket,0)+1
    events=[]
    for obj in objects:
        identity=obj['track_id'];track=tracks.get(identity)
        if (track is not None and (track.camera_id!=group['camera_id'] or track.ended_at is not None)) or (obj.get('confirmed',False) and track is None):
            continue
        previous=group['states'].get(identity)
        state=previous['state'] if previous else None
        if state is None and identity in group['ordinals']:
            state={'version':1,'ordinal':group['ordinals'][identity],'gates':{},'queue':[],'entry':None}
        state,completed=advance(group['compiled'],state,box=obj['box'],frame_id=event['frame_id'],
                                timestamp=timestamp,confirmed=obj.get('confirmed',False))
        group['states'][identity]={'state':state,'track_id':track.id if track else None,'last_seen_at':timestamp}
        group['ordinals'][identity]=state['ordinal'];group['removed'].discard(identity)
        if completed:
            if track is None or not obj.get('confirmed',False):raise ValueError('A completed turn requires its confirmed vehicle track')
            for movement in completed:
                events.append({'id':uuid4(),'camera_id':group['camera_id'],'session_id':sid,'configuration_id':cid,
                    'track_id':track.id,'source_track_id':identity,'observed_label':obj['label'],
                    'config_sha256':group['context']['config_sha256'],**{**movement,
                        'entered_at':_instant(movement['entered_at']),'exited_at':_instant(movement['exited_at'])}})
    if events:
        session.execute(insert(TurningEvent).values(events).on_conflict_do_nothing(
            index_elements=['session_id','configuration_id','source_track_id','occurrence_index']))
    removed=set((event.get('tracking') or {}).get('ended_ids',[]))
    removed.update(identity for identity,obj in canonical.items() if obj['label'] not in VEHICLE_LABELS)
    cutoff=timestamp-timedelta(seconds=cfg['max_gap_seconds'])
    removed.update(identity for identity,row in group['states'].items()
                   if _instant(row['last_seen_at'])<cutoff or _instant(row['last_seen_at'])>timestamp)
    for identity in removed:group['states'].pop(identity,None)
    group['removed'].update(removed)

def flush_states(session):
    """Mandatory checkpoint BEFORE the existing batch commit/SQLite ack."""
    for group in _cache(session).values():
        if not group['dirty']:continue
        sid,cid=group['session_id'],group['configuration_id']
        if not group['closed']:
            values=[{'session_id':sid,'configuration_id':cid,'source_track_id':identity,**row}
                    for identity,row in group['states'].items()]
            for start in range(0,len(values),256):
                statement=insert(TurningTrackState).values(values[start:start+256])
                session.execute(statement.on_conflict_do_update(index_elements=['session_id','configuration_id','source_track_id'],
                    set_={'track_id':statement.excluded.track_id,'state':statement.excluded.state,'last_seen_at':statement.excluded.last_seen_at}))
            removed=list(group['removed'])
            for start in range(0,len(removed),512):
                session.execute(delete(TurningTrackState).where(TurningTrackState.session_id==sid,
                    TurningTrackState.configuration_id==cid,TurningTrackState.source_track_id.in_(removed[start:start+512])))
            cutoff=group['latest']-timedelta(seconds=group['compiled'].config['max_gap_seconds'])
            session.execute(delete(TurningTrackState).where(TurningTrackState.session_id==sid,
                TurningTrackState.configuration_id==cid,or_(TurningTrackState.last_seen_at<cutoff,
                                                           TurningTrackState.last_seen_at>group['latest'])))
        coverage=[{'session_id':sid,'configuration_id':cid,'camera_id':group['camera_id'],
                   'bucket_start':bucket,'analysed_frames':count} for bucket,count in group['coverage'].items()]
        if coverage:
            statement=insert(TurningCoverageBucket).values(coverage)
            session.execute(statement.on_conflict_do_update(index_elements=['session_id','configuration_id','bucket_start'],
                set_={'analysed_frames':TurningCoverageBucket.analysed_frames+statement.excluded.analysed_frames}))
        group['coverage'].clear();group['removed'].clear();group['dirty']=False
