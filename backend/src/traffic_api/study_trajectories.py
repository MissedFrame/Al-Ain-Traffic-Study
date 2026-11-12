"""Finite offline worker-trace extraction. Calibration and physical accuracy remain unaccepted.

Only consecutive confirmed bottom-centre observations are interpolated. Source
presentation timestamps, rather than receipt time or database last boxes, own time.
"""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
from uuid import UUID,uuid5,NAMESPACE_URL

from dataset_tools.paths import safe_file
from study_tools.contracts import canonical,digest
from traffic_api.study_recording import aware
from traffic_api.study_speed import _gate,_crossings,compute_speed


def _integer(value,name,minimum=1):
    if type(value) is not int or value<minimum:raise ValueError(name+' requires an integer in range')
    return value


def _number(value,name):
    if type(value) not in (int,float) or not math.isfinite(value):raise ValueError(name+' requires a finite number')
    return value


def _identity(value):
    try:
        if str(UUID(value))!=value:raise ValueError()
    except (ValueError,TypeError,AttributeError) as exc:raise ValueError('Session requires a canonical UUID') from exc
    return value


def _json(line):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('Duplicate source JSON field')
            result[key]=value
        return result
    try:
        value=json.loads(line,object_pairs_hook=unique,parse_constant=lambda _:(_ for _ in ()).throw(ValueError('Nonfinite source JSON')))
    except (ValueError,UnicodeError,RecursionError) as exc:raise ValueError('Invalid finite source JSON frame') from exc
    if type(value) is not dict or value.get('type')!='frame':raise ValueError('Trace must contain only worker frame objects')
    return value


def extract_speed_samples(project_root,trace_ref,calibration,*,max_line_bytes=2*1024*1024,
                          max_tracks=4096,max_samples=10000,max_points_per_window=10000,
                          max_total_points=100000,max_sessions=8):
    """Return hash-bound compatible samples and complete exclusion accounting.

    Bounds fail the whole import visibly. Invalid boxes are excluded, breaking
    continuity; malformed session/frame/PTS chronology fails the whole trace.
    Return passages use disjoint source-frame windows (no endpoint reuse).
    """
    for value in (max_line_bytes,max_tracks,max_samples,max_points_per_window,max_total_points,max_sessions):
        _integer(value,'Technical bound')
    root=Path(project_root);path=safe_file(root,trace_ref)
    if path.suffix.lower() not in ('.jsonl','.ndjson'):raise ValueError('Select a local worker JSONL trace')
    # Reuse current calibration validation without inventing a distance/approval.
    compute_speed({'calibrations':[calibration],'speed_samples':[]},root)
    gates={'a':_gate(calibration['gate_a']),'b':_gate(calibration['gate_b'])}
    fingerprint=lambda:(path.stat().st_dev,path.stat().st_ino,path.stat().st_size,path.stat().st_mtime_ns)
    before=fingerprint();hasher=hashlib.sha256();clocks={};states={};samples=[]
    excluded=Counter();frames=objects_count=confirmed_count=points_count=0
    def reset(session,reason):
        for key in [key for key in states if key[0]==session]:
            if states[key].get('pending'):excluded[reason]+=1
            del states[key]
    with path.open('rb') as stream:
        while True:
            line=stream.readline(max_line_bytes+1)
            if not line:break
            if len(line)>max_line_bytes:raise ValueError('Worker trace line exceeds technical byte bound')
            hasher.update(line)
            if not line.strip():raise ValueError('Blank source frame line is not permitted')
            row=_json(line);session=_identity(row.get('session_id'));frame=_integer(row.get('frame_id'),'Frame ID')
            _integer(row.get('width'),'Source width');_integer(row.get('height'),'Source height')
            at=aware(row.get('timestamp'));clock=row.get('source_time')
            if type(clock) is not dict or not {'pts','time_base','relative_seconds'}<=set(clock):raise ValueError('Original source PTS/time_base metadata required')
            pts=_integer(clock['pts'],'Source PTS',minimum=-(2**63))
            if pts>=2**63:raise ValueError('Source PTS exceeds signed 64-bit range')
            if type(clock['time_base']) is not str or len(clock['time_base'])>80:raise ValueError('Source rational time base required')
            try:base=Fraction(clock['time_base'])
            except (ValueError,ZeroDivisionError) as exc:raise ValueError('Invalid rational source time base') from exc
            if base<=0:raise ValueError('Source time base must be positive')
            instant=pts*base;relative=_number(clock['relative_seconds'],'Source relative seconds')
            if session not in clocks:
                if len(clocks)>=max_sessions:raise ValueError('Source session count exceeds technical bound')
                if frame!=1:raise ValueError('Full worker session trace must begin at source frame 1')
                if abs(relative)>1e-9:raise ValueError('Full trace must start at source relative zero')
                clocks[session]={'first':instant,'origin':at,'previous':None,'previous_at':None,'frame':None,'frames':0,'time_bases':set()}
            state=clocks[session];expected=instant-state['first']
            if abs(relative-float(expected))>max(1e-9,abs(relative)*1e-12):raise ValueError('Source relative time does not match rational PTS')
            expected_at=state['origin']+timedelta(seconds=float(expected))
            if abs((at-expected_at).total_seconds())>1e-6:raise ValueError('Source timestamp origin does not match rational PTS')
            if state['previous'] is not None:
                if instant<=state['previous'] or at<=state['previous_at'] or frame<=state['frame']:raise ValueError('Source PTS, frame IDs and timestamps must strictly increase')
                if frame!=state['frame']+1:
                    excluded['missing_source_frames']+=frame-state['frame']-1;reset(session,'window_broken_by_source_frame_gap')
            state.update(previous=instant,previous_at=at,frame=frame,frames=state['frames']+1)
            state['time_bases'].add(str(base));frames+=1
            if len(state['time_bases'])>64:raise ValueError('Source time-base changes exceed technical bound')
            objects=row.get('objects')
            if type(objects) is not list or len(objects)>max_tracks:raise ValueError('Source frame object count exceeds technical track bound')
            seen=set();confirmed=set()
            for obj in objects:
                objects_count+=1
                if type(obj) is not dict:raise ValueError('Source object must be metadata object')
                identifier=obj.get('track_id')
                if type(identifier) is not str or not identifier.startswith(session+':'):raise ValueError('Object track/session identity mismatch')
                suffix=identifier[len(session)+1:]
                if len(suffix)>19 or not suffix.isascii() or not suffix.isdigit() or suffix.startswith('0'):raise ValueError('Positive bounded canonical source track ID required')
                track=int(suffix);key=(session,track)
                if track>=2**63:raise ValueError('Source track ID exceeds signed 64-bit range')
                if key in seen:raise ValueError('Duplicate source track within frame')
                seen.add(key)
                if type(obj.get('confirmed')) is not bool:raise ValueError('Source confirmation must be boolean')
                box=obj.get('box')
                valid_box=type(box) is list and len(box)==4
                if valid_box:
                    try:
                        x1,y1,x2,y2=[_number(value,'Box coordinate') for value in box]
                        valid_box=0<=x1<x2<=1 and 0<=y1<y2<=1
                    except ValueError:valid_box=False
                if not valid_box:
                    excluded['invalid_box_observations']+=1
                    if states.pop(key,None):excluded['track_continuity_broken_invalid_box']+=1
                    continue
                if not obj['confirmed']:
                    excluded['unconfirmed_observations']+=1
                    if states.pop(key,None):excluded['track_continuity_broken_unconfirmed']+=1
                    continue
                confirmed.add(key);confirmed_count+=1;point=((x1+x2)/2,y2)
                current={'at':at.isoformat(),'x':point[0],'y':point[1]}
                previous=states.get(key)
                if previous is None:
                    states[key]={'point':point,'at':at,'row':current,'frame':frame,'pending':None,'points':[]};continue
                if previous.get('ambiguous'):
                    excluded['ambiguous_contiguous_run_observations']+=1
                    continue
                points=[(previous['at'],previous['point']),(at,point)]
                hits=sorted([(value,name) for name,gate in gates.items() for value in _crossings(points,gate)])
                if previous['pending']:
                    previous['points'].append(current)
                    if len(previous['points'])>max_points_per_window:raise ValueError('Pending passage exceeds technical point bound')
                ambiguous=False
                if len(hits)==2 and hits[0][0]==hits[1][0]:
                    excluded['simultaneous_gate_crossings']+=1;ambiguous=True
                if not ambiguous:
                    for crossed,gate_name in hits:
                        if previous['pending'] is None:
                            previous['pending']=gate_name;previous['points']=[previous['row'],current]
                            if len(previous['points'])>max_points_per_window:raise ValueError('Pending passage exceeds technical point bound')
                            previous['start_frame']=previous['frame']
                        elif previous['pending']==gate_name:
                            excluded['repeated_gate_before_complete_passage']+=1;ambiguous=True;break
                        else:
                            if len(samples)>=max_samples:raise ValueError('Extracted passage count exceeds technical bound')
                            points_count+=len(previous['points'])
                            if points_count>max_total_points:raise ValueError('Extracted source points exceed technical total bound')
                            samples.append({'session_id':session,'source_track_id':track,'observations':previous['points'],
                                '_frames':[previous['start_frame'],frame]})
                            # Never reuse the last observation in a later passage.
                            states.pop(key,None);previous=None;break
                if previous is not None:
                    if ambiguous:previous.update(pending=None,points=[],ambiguous=True)
                    previous.update(point=point,at=at,row=current,frame=frame)
            for key in [key for key in states if key[0]==session and key not in confirmed]:
                if states[key]['pending']:excluded['incomplete_passage_missing_confirmed_observation']+=1
                del states[key]
            if len(states)>max_tracks:raise ValueError('Active source track state exceeds technical bound')
    if not frames:raise ValueError('Worker trace has no source frames')
    if fingerprint()!=before:raise ValueError('Worker trace changed during extraction')
    for state in states.values():
        if state['pending']:excluded['incomplete_passage_at_trace_end']+=1
    source_hash=hasher.hexdigest();calibration_hash=digest(calibration)
    for sample in samples:
        identity=[source_hash,calibration_hash,sample['session_id'],sample['source_track_id'],sample.pop('_frames')]
        sample.update(id=str(uuid5(NAMESPACE_URL,'study-trajectory:'+digest(identity))),
            calibration_id=calibration['id'],source_ref=trace_ref,source_sha256=source_hash)
    return {'samples':samples,'excluded':[{'reason':key,'count':count} for key,count in sorted(excluded.items())],
        'provenance':{'algorithm':'confirmed_bottom_center_rational_pts_disjoint_two_gate_windows_v1',
            'trace_ref':trace_ref,'source_sha256':source_hash,'frames':frames,'objects':objects_count,
            'confirmed_observations':confirmed_count,'extracted_passages':len(samples),'extracted_points':points_count,
            'calibration_id':calibration['id'],'calibration_version':calibration['version'],'calibration_sha256':calibration_hash,
            'sessions':[{'session_id':key,'origin':value['origin'].isoformat(),'first_pts_rational':str(value['first']),
                'frames':value['frames'],'time_bases':sorted(value['time_bases'])} for key,value in sorted(clocks.items())],
            'technical_bounds':{'line_bytes':max_line_bytes,'active_tracks':max_tracks,'samples':max_samples,
                'points_per_window':max_points_per_window,'total_extracted_points':max_total_points,'sessions':max_sessions},
            'source_points_extracted_from_worker_trace':True,'source_video_decode_revalidated':False,
            'field_acceptance':False,'live_automatic_speed_producer':False,
            'limitations':['Existing worker metadata is test evidence, not independently accepted detector/tracker or calibration accuracy.',
                'Interpolation uses only consecutive source frame IDs with confirmed valid boxes; tracker identity errors and sparse source PTS gaps remain review requirements.',
                'Synthetic gate positions and distances must never be represented as field engineering measurements.']}}
