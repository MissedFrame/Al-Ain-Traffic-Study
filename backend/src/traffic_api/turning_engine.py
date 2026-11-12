"""Bounded ordered approach-gate matching on already observed CPU tracks.

Schematic approach names and turn labels are supplied by the operator. Neither
camera bearing nor physical-vehicle identity is inferred by this module.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from uuid import UUID
from zoneinfo import ZoneInfo

from traffic_api.passage_engine import VEHICLE_LABELS, _advance_validated as advance_gate, validate_config as validate_gate

APPROACHES=('north','east','south','west')
DIRECTIONS=('negative_to_positive','positive_to_negative')
TURNS=('left','through','right')
FIELDS={'version','algorithm','anchor','timezone_name','deadband','stable_observations',
        'max_gap_seconds','max_traversal_seconds','eligible_labels','repeat_policy','aggregation_time',
        'approaches','routes','peak_periods','peak_step_minutes'}

def _label(value):
    if not isinstance(value,str) or not 1<=len(value.strip())<=80 or any(ord(c)<32 for c in value):
        raise ValueError('Approach labels must be short nonempty plain text')
    return value.strip()

def _minute(value):
    if not isinstance(value,str) or len(value)!=5 or value[2]!=':' or not (value[:2]+value[3:]).isascii() or not (value[:2]+value[3:]).isdigit():
        raise ValueError('Peak period times must use HH:MM')
    hour,minute=int(value[:2]),int(value[3:])
    if hour>24 or minute>=60 or (hour==24 and minute!=0) or minute%15:
        raise ValueError('Peak period boundaries must be quarter hours within one local day')
    return hour*60+minute

def _gate(config, approach):
    return {'algorithm':'line_crossing_v1','anchor':'bottom_center','start':approach['start'],'end':approach['end'],
            'deadband':config['deadband'],'stable_observations':config['stable_observations'],
            'max_gap_seconds':config['max_gap_seconds'],'timezone_name':config['timezone_name'],
            'positive_label':'Positive side','negative_label':'Negative side',
            'eligible_labels':list(VEHICLE_LABELS),'repeat_policy':'every_stable_crossing'}

def _touches(a,b,c,d):
    def cross(p,q,r):return (q[0]-p[0])*(r[1]-p[1])-(q[1]-p[1])*(r[0]-p[0])
    def on(p,q,r):return abs(cross(p,q,r))<1e-10 and min(p[0],q[0])-1e-10<=r[0]<=max(p[0],q[0])+1e-10 and min(p[1],q[1])-1e-10<=r[1]<=max(p[1],q[1])+1e-10
    if any((on(a,b,c),on(a,b,d),on(c,d,a),on(c,d,b))):return True
    return cross(a,b,c)*cross(a,b,d)<0 and cross(c,d,a)*cross(c,d,b)<0

def validate_config(value):
    if not isinstance(value,dict) or set(value)!=FIELDS:
        raise ValueError('Turning configuration fields do not match the supported contract')
    if (type(value['version']) is not int or value['version']!=1 or value['algorithm']!='ordered_approaches_v1'
        or value['anchor']!='bottom_center' or value['eligible_labels']!=list(VEHICLE_LABELS)
        or value['repeat_policy']!='every_ordered_pair' or value['aggregation_time']!='entry'):
        raise ValueError('Unsupported turning policy')
    approaches=value['approaches']
    if not isinstance(approaches,list) or not 2<=len(approaches)<=4:
        raise ValueError('Configure two to four approach gates')
    normalized=[];seen=set()
    for approach in approaches:
        if not isinstance(approach,dict) or set(approach)!={'key','label','start','end','enter_direction'}:
            raise ValueError('Invalid approach fields')
        key=approach['key']
        if key not in APPROACHES or key in seen or approach['enter_direction'] not in DIRECTIONS:
            raise ValueError('Approach keys must be unique and crossing directions explicit')
        gate=validate_gate(_gate(value,approach))
        normalized.append({**approach,'label':_label(approach['label']),'start':gate['start'],'end':gate['end']})
        seen.add(key)
    for index,a in enumerate(normalized):
        for b in normalized[index+1:]:
            if _touches(a['start'],a['end'],b['start'],b['end']):
                raise ValueError('Approach gates must not touch or overlap')
    maximum=value['max_traversal_seconds']
    if type(maximum) not in (int,float) or not math.isfinite(maximum) or not 1<=maximum<=600 or maximum<value['max_gap_seconds']:
        raise ValueError('Maximum traversal must be 1 to 600 seconds and at least the observation gap')
    routes=value['routes']
    if not isinstance(routes,list) or not 1<=len(routes)<=12:
        raise ValueError('Configure one to twelve directed routes')
    pairs=set()
    for route in routes:
        if not isinstance(route,dict) or set(route)!={'from_approach','to_approach','turn'}:
            raise ValueError('Invalid route fields')
        pair=(route['from_approach'],route['to_approach'])
        if pair[0] not in seen or pair[1] not in seen or pair[0]==pair[1] or pair in pairs or route['turn'] not in TURNS:
            raise ValueError('Routes require distinct configured approaches, unique pairs and an explicit turn')
        pairs.add(pair)
    periods=value['peak_periods']
    if not isinstance(periods,dict) or set(periods)!={'am','pm'}:
        raise ValueError('Specify AM and PM peak periods')
    for period in periods.values():
        if not isinstance(period,dict) or set(period)!={'start','end'} or _minute(period['end'])-_minute(period['start'])<60:
            raise ValueError('Each peak period must span at least one hour within the local day')
    if type(value['peak_step_minutes']) is not int or value['peak_step_minutes'] not in (15,60):
        raise ValueError('Peak stepping must be explicitly 15 or 60 minutes')
    normalized.sort(key=lambda row:APPROACHES.index(row['key']))
    return {**deepcopy(value),'approaches':normalized,'max_traversal_seconds':float(maximum),
            'deadband':gate['deadband'],'max_gap_seconds':gate['max_gap_seconds']}

def config_sha256(config):
    value=validate_config(config)
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

def validate_context(value):
    if value is None:return None
    if not isinstance(value,dict) or set(value)!={'version','configuration_id','config','config_sha256'} or type(value['version']) is not int or value['version']!=1:
        raise ValueError('Invalid turning capture context')
    config=validate_config(value['config'])
    if config_sha256(config)!=value['config_sha256']:raise ValueError('Turning configuration digest mismatch')
    return {'version':1,'configuration_id':str(UUID(value['configuration_id'])),'config':config,'config_sha256':value['config_sha256']}

@dataclass(frozen=True)
class Prepared:
    config:dict
    gates:tuple
    routes:dict

def prepare(config):
    config=validate_config(config)
    return Prepared(config,tuple((approach,validate_gate(_gate(config,approach))) for approach in config['approaches']),
                    {(row['from_approach'],row['to_approach']):row['turn'] for row in config['routes']})

def _instant(value):
    if isinstance(value,str):value=datetime.fromisoformat(value.replace('Z','+00:00'))
    if not isinstance(value,datetime) or value.tzinfo is None or value.utcoffset() is None:raise ValueError('Turning timestamps require a time zone')
    return value.astimezone(timezone.utc)

def advance(config,state,*,box,frame_id,timestamp,confirmed):
    """Return transaction-owned bounded state and newly completed movements.

    Geometry confirmations may arrive in a different order from the crossings.
    A watermark held by unresolved earlier edges prevents exit-before-entry
    confirmation from losing or incorrectly pairing the actual entry.
    """
    compiled=config if isinstance(config,Prepared) else prepare(config)
    cfg=compiled.config;now=_instant(timestamp)
    if type(frame_id) is not int or frame_id<0 or type(confirmed) is not bool:raise ValueError('Invalid turning observation metadata')
    state=deepcopy(state) if state else {'version':1,'ordinal':0,'gates':{},'queue':[],'entry':None}
    if state.get('last_frame') is not None and frame_id<=state['last_frame']:
        return state,[]
    previous=_instant(state['last_at']) if state.get('last_at') else None
    if previous is not None and (now<previous or (now-previous).total_seconds()>cfg['max_gap_seconds']):
        state={'version':1,'ordinal':state['ordinal'],'gates':{},'queue':[],'entry':None}
    pending=state['queue'];watermark=now
    for approach,gate in compiled.gates:
        key=approach['key']
        gate_state,crossings=advance_gate(gate,state['gates'].get(key),box=box,frame_id=frame_id,timestamp=now,confirmed=confirmed,copy_state=False)
        state['gates'][key]=gate_state
        for event in crossings:
            pending.append({**event,'approach':key,'role':'entry' if event['direction']==approach['enter_direction'] else 'exit'})
        edge=gate_state.get('edge')
        contact=gate_state.get('contact')
        for unresolved in [edge.get('crossed_at') if edge else None,contact.get('at') if contact else None]:
            if unresolved:watermark=min(watermark,_instant(unresolved))
        for unresolved in gate_state.get('pending',[]):
            watermark=min(watermark,_instant(unresolved['crossed_at']))
    if len(pending)>64:raise ValueError('Turning confirmation buffer exceeded its bounded capacity')
    pending.sort(key=lambda event:(event['crossed_at'],event['approach']))
    ready=[event for event in pending if _instant(event['crossed_at'])<watermark]
    state['queue']=[event for event in pending if _instant(event['crossed_at'])>=watermark]
    events=[]
    for index,event in enumerate(ready):
        at=_instant(event['crossed_at'])
        # Coincident gate crossings do not establish a unique ordered path.
        if ((index and ready[index-1]['crossed_at']==event['crossed_at']) or
            (index+1<len(ready) and ready[index+1]['crossed_at']==event['crossed_at'])):
            state['entry']=None
            continue
        entry=state['entry']
        if entry and (at-_instant(entry['crossed_at'])).total_seconds()>cfg['max_traversal_seconds']:
            state['entry']=entry=None
        if event['role']=='entry':
            # A second entry without an exit is ambiguous; do not guess a route.
            state['entry']=None if entry else event
        elif entry:
            elapsed=(at-_instant(entry['crossed_at'])).total_seconds()
            turn=compiled.routes.get((entry['approach'],event['approach']))
            if turn is not None and 0<elapsed<=cfg['max_traversal_seconds']:
                state['ordinal']+=1
                events.append({'occurrence_index':state['ordinal'],'from_approach':entry['approach'],
                    'to_approach':event['approach'],'turn':turn,'entered_at':entry['crossed_at'],
                    'exited_at':event['crossed_at'],'entry_frame_before':entry['frame_before'],
                    'entry_frame_after':entry['frame_after'],'exit_frame_before':event['frame_before'],
                    'exit_frame_after':event['frame_after']})
            state['entry']=None
    # Expiry follows the resolved event-time watermark, not confirmation wall
    # time: an already observed valid exit may still await stable confirmation.
    if state['entry'] and (watermark-_instant(state['entry']['crossed_at'])).total_seconds()>cfg['max_traversal_seconds']:
        state['entry']=None
    state.update(last_frame=frame_id,last_at=now.isoformat())
    return state,events
