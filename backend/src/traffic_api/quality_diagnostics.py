"""Bounded OFFLINE evidence diagnostics; never changes authoritative counts.

Units are observations, source-track transitions and incomplete model paths.
They are not unique physical vehicles, detector misses, or false positives.
"""
from collections import Counter,OrderedDict
from copy import deepcopy
from datetime import datetime,timezone
import math
from traffic_api.turning_engine import advance,prepare,config_sha256

MOTOR_LABELS={'car','motorcycle','bus','truck'}

def instant(value):
    if isinstance(value,str):value=datetime.fromisoformat(value.replace('Z','+00:00'))
    if not isinstance(value,datetime) or value.tzinfo is None or value.utcoffset() is None:raise ValueError('Diagnostic time must be timezone aware')
    return value.astimezone(timezone.utc)

def number(value,minimum,maximum):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or not minimum<=value<=maximum:
        raise ValueError('Diagnostic numeric value outside its finite bounds')
    return value

class QualityDiagnostics:
    def __init__(self,config=None,*,max_tracks=512,max_samples=128,edge_margin=.01,endpoint_margin=.03):
        for value,limit in ((max_tracks,10000),(max_samples,10000)):
            if type(value)is not int or not 1<=value<=limit:raise ValueError('Invalid diagnostic capacity')
        self.compiled=prepare(config) if config is not None else None
        self.max_tracks=max_tracks;self.max_samples=max_samples
        self.edge_margin=number(edge_margin,0,.1);self.endpoint_margin=number(endpoint_margin,0,.2)
        self.tracks=OrderedDict();self.watermarks={};self.counts=Counter();self.samples=[];self.finished=False

    @staticmethod
    def pending(row):return bool((row.get('geometry') or {}).get('entry') or (row.get('geometry') or {}).get('queue'))

    def sample(self,reason,session_id,frame_id,track_id=None,**details):
        self.counts[reason]+=1
        if len(self.samples)<self.max_samples:
            self.samples.append({'reason':reason,'session_id':session_id,'frame_id':frame_id,'source_track_id':track_id,**details})
        else:self.counts['samples_not_retained']+=1

    def discard(self,key,reason,frame_id):
        row=self.tracks.pop(key)
        if self.pending(row):self.sample('incomplete_geometry_'+reason,key[0],frame_id,key[1])
        if self.compiled and row['motor_seen'] and not row['completed']:
            self.sample('source_tracks_without_complete_pair_'+reason,key[0],frame_id,key[1])

    def observe(self,frame):
        if self.finished:raise ValueError('Diagnostics already finalized')
        sid=frame.get('session_id');fid=frame.get('frame_id');objects=frame.get('objects')
        if not isinstance(sid,str) or not 1<=len(sid)<=128 or type(fid)is not int or fid<0 or not isinstance(objects,list) or len(objects)>300:
            raise ValueError('Invalid diagnostic frame envelope')
        now=instant(frame.get('timestamp'))
        if sid not in self.watermarks and len(self.watermarks)>=8:raise ValueError('Separate diagnostic runs for more than eight sessions')
        normalized={}
        for obj in objects:
            if not isinstance(obj,dict):raise ValueError('Diagnostic objects must be mappings')
            identity=obj.get('track_id');label=obj.get('label');box=obj.get('box');confirmed=obj.get('confirmed',True)
            if isinstance(identity,bool) or not isinstance(identity,(int,str)) or not str(identity) or len(str(identity))>128 or not isinstance(label,str) or not label.strip() or len(label)>120 or type(confirmed)is not bool:
                raise ValueError('Invalid diagnostic object identity')
            if not isinstance(box,list) or len(box)!=4:raise ValueError('Invalid diagnostic box')
            box=[number(v,0,1) for v in box]
            if box[2]<=box[0] or box[3]<=box[1]:raise ValueError('Invalid diagnostic box extent')
            normalized[str(identity)]={'label':label,'box':box,'confirmed':confirmed}
        tracking=frame.get('tracking',{})
        if tracking is None:tracking={}
        if not isinstance(tracking,dict):raise ValueError('Invalid diagnostic tracking envelope')
        ended=tracking.get('ended_ids',[])
        if not isinstance(ended,list) or len(ended)>512 or any(isinstance(v,bool) or not isinstance(v,(int,str)) or len(str(v))>128 for v in ended):
            raise ValueError('Invalid diagnostic ended IDs')
        previous_watermark=self.watermarks.get(sid)
        if previous_watermark is not None and fid<=previous_watermark:
            self.counts['replayed_frames_ignored']+=1;return
        self.watermarks[sid]=fid;self.counts['frames']+=1
        for identity,obj in normalized.items():
            key=(sid,identity);old=self.tracks.get(key);motor=obj['label'] in MOTOR_LABELS
            self.counts['observations']+=1
            if motor:self.counts['motor_vehicle_observations']+=1
            if old is None:
                if len(self.tracks)>=self.max_tracks:
                    self.discard(next(iter(self.tracks)),'capacity_eviction',fid)
                    self.counts['track_capacity_evictions']+=1
                old={'last_at':now,'label':obj['label'],'geometry':None,'completed':0,'motor_seen':False}
            else:
                if old['label']!=obj['label']:self.sample('label_transition',sid,fid,identity,previous=old['label'],current=obj['label'])
                gap=(now-old['last_at']).total_seconds()
                limit=self.compiled.config['max_gap_seconds'] if self.compiled else .5
                if gap>limit or gap<0:self.sample('continuity_gap_transition',sid,fid,identity,gap_seconds=gap)
            box=obj['box']
            if min(box[0],box[1],1-box[2],1-box[3])<=self.edge_margin:
                self.sample('edge_touch_observation',sid,fid,identity,proxy_only=True)
            before_pending=self.pending(old);events=[]
            if self.compiled and motor:
                anchor=((box[0]+box[2])/2,box[3])
                for approach in self.compiled.config['approaches']:
                    distance=min(math.dist(anchor,approach['start']),math.dist(anchor,approach['end']))
                    if distance<=self.endpoint_margin:self.sample('endpoint_proximity_observation',sid,fid,identity,approach=approach['key'],proxy_only=True)
                old['geometry'],events=advance(self.compiled,old['geometry'],box=box,frame_id=fid,timestamp=now,confirmed=obj['confirmed'])
                for event in events:
                    old['completed']+=1;self.counts['model_completed_movements']+=1
                    self.sample('model_completed_'+event['turn'],sid,fid,identity,from_approach=event['from_approach'],to_approach=event['to_approach'])
            elif not motor:old['geometry']=None
            if before_pending and not self.pending(old) and not events:
                self.sample('pending_path_cleared_without_completion',sid,fid,identity)
            old.update(last_at=now,label=obj['label'],motor_seen=old['motor_seen'] or motor)
            self.tracks[key]=old;self.tracks.move_to_end(key)
        for identity in ended:
            key=(sid,str(identity))
            if key in self.tracks:self.discard(key,'track_end',fid)
        # Bounded history independent of total video length; TTL is diagnostic
        # retention, not a change to tracker or authoritative counting policy.
        for key,row in list(self.tracks.items()):
            if key[0]==sid and (now-row['last_at']).total_seconds()>5:
                self.discard(key,'diagnostic_ttl',fid)

    def finish(self):
        if not self.finished:
            for key in list(self.tracks):self.discard(key,'eof',self.watermarks[key[0]])
            self.finished=True
        return self.snapshot()

    def snapshot(self):
        return {'kind':'OFFLINE MODEL-EVIDENCE DIAGNOSTICS; NOT PHYSICAL TRUTH OR AUTHORITATIVE COUNTS',
            'configuration_sha256':config_sha256(self.compiled.config) if self.compiled else None,
            'counters':dict(self.counts),'samples':deepcopy(self.samples),'samples_limit':self.max_samples,
            'active_tracks':len(self.tracks),'active_tracks_limit':self.max_tracks,'finished':self.finished,
            'limits':['Edge touching and endpoint proximity are proxies, not established truncation or false turns.',
                      'Observation and source-track counters are not unique physical vehicles, misses or false positives.',
                      'No IDs are merged, no thresholds/gates changed, and no authoritative events are written.',
                      'Capacity evictions/truncation are explicit; this diagnostic cannot certify complete path coverage.']}
