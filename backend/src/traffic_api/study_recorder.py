"""Operator-invoked segmented recording; never starts a camera or inference.

The foreground owner alone controls its ffmpeg child. Stop uses a private marker,
not an arbitrary PID. Recovery probes actual retained files and preserves losses.
Editable clock origins and local files do not certify survey continuity.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

from dataset_tools.paths import safe_file, _absolute_path_without_reparse, _validate_relative_path
from traffic_api.study_recording import aware, finite, digest_file, probe_media
from traffic_api.process_job import ProcessJob

MAX_SEGMENTS = 20000
MAX_METADATA = 16 * 1024 * 1024
DEFAULT_MAX_BYTES = 64 * 1024**3
DEFAULT_MAX_SEGMENT_BYTES = 2 * 1024**3


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _write(path, value):
    """Durable replacement inside the already verified, exclusively held run."""
    data = _json(value)
    if len(data) > MAX_METADATA:
        raise ValueError('Recorder metadata exceeds 16 MiB bound')
    temp = path.with_name(path.name + '.new')
    with temp.open('wb') as stream:
        stream.write(data); stream.flush(); os.fsync(stream.fileno())
    os.replace(temp, path)


def _read(path):
    if path.stat().st_size > MAX_METADATA:
        raise ValueError('Recorder metadata exceeds 16 MiB bound')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate recorder JSON key')
            result[key] = value
        return result
    return json.loads(path.read_text('utf-8'), object_pairs_hook=unique,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite recorder JSON')))


def _directory(root, relative, *, create=False):
    _validate_relative_path(relative)
    result = root.joinpath(*relative.split('/'))
    if create:
        # Check each existing ancestor before creating anything beneath it.
        ancestor = result.parent
        while not ancestor.exists():
            ancestor = ancestor.parent
        _absolute_path_without_reparse(ancestor)
        result.mkdir(parents=True, exist_ok=False)
    return _absolute_path_without_reparse(result)


@contextmanager
def _lock(directory):
    """OS releases this byte lock if the foreground owner crashes."""
    lock_path = directory / 'owner.lock'
    if lock_path.exists():
        safe_file(directory, 'owner.lock')
    stream = lock_path.open('a+b')
    stream.seek(0, 2)
    if not stream.tell():
        stream.write(b'0'); stream.flush()
    stream.seek(0)
    acquired = False
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        acquired = True
        yield
    except OSError as exc:
        if not acquired:
            raise ValueError('Recorder run is owned by another active process') from exc
        raise
    finally:
        if acquired:
            stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


def validate_source(root, source):
    if type(source) is not str:
        raise ValueError('Source must be a local file or explicit loopback RTSP URL')
    if '://' in source:
        parsed = urlsplit(source)
        if (parsed.scheme != 'rtsp' or parsed.hostname not in {'127.0.0.1', '::1', 'localhost'}
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.port not in (None, 8554) or not parsed.path or parsed.path == '/'):
            raise ValueError('Only credential-free loopback RTSP on port 8554 is supported')
        return source, 'operator_invoked_loopback_rtsp'
    path = safe_file(root, source)
    if path.suffix.lower() not in {'.mp4', '.mov', '.mkv', '.avi', '.webm'}:
        raise ValueError('A supported retained video file is required')
    return str(path), 'existing_local_file_test'


def _inspect_copy_source(resolved, kind):
    """Inspect supported encoded input; never choose an implicit encoder."""
    args=[shutil.which('ffprobe'),'-v','error']
    if kind=='operator_invoked_loopback_rtsp':
        args += ['-rtsp_transport','tcp','-timeout','10000000']
    args += ['-select_streams','v:0','-show_entries',
        'stream=codec_name,time_base,start_time:format=format_name','-of','json',resolved]
    try:
        result=subprocess.run(args,capture_output=True,text=True,timeout=15,check=True)
        media=json.loads(result.stdout)
        stream = _first_video_stream(media)
        container = media.get('format', {})
        if not isinstance(container, dict) or not isinstance(container.get('format_name', ''), str):
            raise ValueError('Invalid recorder container metadata')
        formats=container.get('format_name','').split(',')
        if stream.get('codec_name') not in {'h264','av1'} or (
                kind=='existing_local_file_test' and 'mp4' not in formats):
            raise ValueError('Recorder packet-copy requires H264 or AV1 in MP4, or a compatible explicit loopback RTSP stream; implicit transcoding is disabled')
        return {'codec':stream['codec_name'],'format':','.join(formats),
            'time_base':stream.get('time_base'),'start_time':stream.get('start_time')}
    except (subprocess.SubprocessError,OSError,KeyError,IndexError,TypeError,json.JSONDecodeError) as error:
        raise ValueError('Recorder copy-source inspection failed') from error


def _load(root, relative):
    directory = _directory(root, relative)
    config = _read(safe_file(directory, 'job.json'))
    if config.get('schema_version') != 1 or str(UUID(config['run_id'])) != config['run_id']:
        raise ValueError('Invalid recorder job identity')
    aware(config['started_at'])
    # A recording remains recoverable, and stoppable, if its original test
    # source is later unavailable. Never dereference that source during stop.
    if '://' in config['source']:
        validate_source(root, config['source'])
    else:
        _validate_relative_path(config['source'])
    state_path = directory / 'state.json'
    if state_path.exists():
        state = _read(safe_file(directory, 'state.json'))
        if state.get('config_sha256') != hashlib.sha256(_json(config)).hexdigest():
            raise ValueError('Recorder job configuration changed')
    return directory, config


def request_stop(project_root, run_dir):
    root = _absolute_path_without_reparse(Path(project_root))
    directory, config = _load(root, run_dir)
    marker = directory / 'stop.json'
    if marker.exists():
        safe_file(directory, marker.name)
        return {'state':'stop_already_requested', 'run_id':config['run_id']}
    # Exclusive creation: repeated stop never rewrites another intent.
    with marker.open('xb') as stream:
        stream.write(_json({'run_id':config['run_id'], 'requested_at':datetime.now(timezone.utc).isoformat()}))
    return {'state':'stop_requested', 'run_id':config['run_id']}


def _reconcile(root, directory, config, *, state, exit_code=None):
    listing = directory / 'segments.csv'
    entries = []
    if listing.exists():
        listing = safe_file(directory, listing.name)
        if listing.stat().st_size > MAX_METADATA:
            raise ValueError('Segment listing exceeds bound')
        with listing.open(newline='', encoding='utf-8') as stream:
            for row in csv.reader(stream):
                if len(entries) >= MAX_SEGMENTS or len(row) != 3:
                    raise ValueError('Invalid or excessive segment list')
                name, start, end = row
                if Path(name).name != name or not name.startswith('segment-') or not name.endswith('.mp4'):
                    raise ValueError('Unsafe segment listing')
                left, right = finite(float(start)), finite(float(end))
                if right <= left or entries and left < entries[-1][1]:
                    raise ValueError('Segment listing must be ordered without overlap')
                entries.append((name, left, right))
    indexed = {name:(start,end) for name,start,end in entries}
    files = sorted(directory.glob('segment-*.mp4'))
    if len(files) > MAX_SEGMENTS:
        raise ValueError('Recorder segment count exceeds bound')
    prior_path = directory / 'state.json'
    previous = _read(safe_file(directory,'state.json')) if prior_path.exists() else {}
    prior = {row['path']:row for row in previous.get('recording_segments', [])}
    segments = []; invalid = []; diagnostics = []
    origin = aware(config['started_at'])
    for path in files:
        path = safe_file(directory, path.name)
        relative = path.relative_to(root).as_posix()
        try:
            if path.name not in indexed:
                raise ValueError('No closed-segment source timeline entry')
            evidence = probe_media(path)
            if relative in prior and prior[relative]['sha256'] != evidence['sha256']:
                raise ValueError('Previously verified retained segment hash changed')
            left, right = indexed[path.name]
            # Container duration is independently measured; CSV anchors only
            # asserted source origin. Neither certifies an actual field clock.
            row = {'id':str(uuid5(UUID(config['run_id']),path.name)), 'path':relative,
                'sha256':evidence['sha256'], 'started_at':(origin+timedelta(seconds=left)).isoformat(),
                'duration_seconds':evidence['duration_seconds']}
            segments.append(row)
            diagnostics.append({'id':row['id'], 'listed_start_seconds':left,
                'listed_end_seconds':right, **evidence,
                'frame_pts_origin_offset_seconds':evidence.get('first_pts_seconds'),
                'timeline_mapping':'csv_source_origin_plus_reset_segment_pts_not_independently_certified',
                'duration_basis':'measured_container_duration; see retained first/last frame PTS'})
        except (ValueError, OSError, KeyError, TypeError) as exc:
            # Preserve corrupt/tampered bytes under a unique quarantine name.
            quarantine = directory / ('quarantine-' + str(uuid4()) + '-' + path.name)
            path.rename(quarantine)
            invalid.append({'file':path.name, 'quarantine':quarantine.name, 'reason':str(exc)})
    present = {Path(row['path']).name for row in segments}
    for name,left,right in entries:
        if name not in present and not any(row['file']==name for row in invalid):
            invalid.append({'file':name, 'reason':'Listed retained segment missing',
                'start_seconds':left, 'end_seconds':right})
    # Preserve previous loss findings across repeated recover calls.
    invalid = previous.get('invalid_segments', []) + [row for row in invalid
        if row not in previous.get('invalid_segments', [])]
    intervals = sorted((aware(row['started_at']), aware(row['started_at'])+
        timedelta(seconds=row['duration_seconds'])) for row in segments)
    gaps = []
    for first,second in zip(intervals,intervals[1:]):
        if second[0] > first[1]:
            gaps.append({'start':first[1].isoformat(),'end':second[0].isoformat(),
                         'seconds':(second[0]-first[1]).total_seconds()})
    result = {'schema_version':1, 'run_id':config['run_id'], 'state':state,
        'config_sha256':hashlib.sha256(_json(config)).hexdigest(),
        'exit_code':exit_code, 'recording_segments':segments, 'invalid_segments':invalid,
        'segment_diagnostics':diagnostics, 'gaps_between_retained_segments':gaps,
        'retained_seconds_sum':sum(row['duration_seconds'] for row in segments),
        'source_clock_mapping':'operator_asserted_origin_not_independently_verified',
        'source_kind':config['source_kind'], 'continuous_72h':False, 'field_accepted':False,
        'retained_media_bytes':sum(row.get('size_bytes',0) for row in diagnostics),
        'operational_byte_limits':{'max_bytes':config.get('max_bytes'),
            'max_segment_bytes':config.get('max_segment_bytes'),
            'enforcement':'0.5s polling plus at most 10s graceful-stop deadline; threshold overshoot is possible'},
        'recording_mode':config.get('recording_mode','legacy_libx264_transcode'),
        'segment_cut_policy':config.get('segment_cut_policy','legacy_forced_keyframes'),
        'clock_and_internal_gap_acceptance':'unverified; no zero-gap field continuity claim',
        'timeline_mapping_warnings':[{'id':row['id'],'reason':'nonzero_retained_first_pts_requires_mapping_review'}
            for row in diagnostics if config.get('recording_mode')=='codec_preserving_packet_copy'
            and row.get('first_pts_seconds') not in (None,0)],
        'recovery_scope':'local retained media and manifest reconciliation only; no host RTO/RPO claim',
        'completed_at':datetime.now(timezone.utc).isoformat()}
    # Preserve each completed/recovered phase. state.json is the current pointer,
    # not immutable history; earlier evidence is never silently overwritten.
    history = directory/'history'
    history.mkdir(exist_ok=True)
    _absolute_path_without_reparse(history)
    if len(list(history.iterdir())) >= 1000:
        raise ValueError('Recorder history phase bound reached')
    result['phase_id'] = str(uuid4())
    with (history/(result['phase_id']+'.json')).open('xb') as stream:
        stream.write(_json(result));stream.flush();os.fsync(stream.fileno())
    _write(directory/'state.json',result)
    return result


def recover_recording(project_root, run_dir):
    root = _absolute_path_without_reparse(Path(project_root))
    directory, config = _load(root, run_dir)
    with _lock(directory):
        return _reconcile(root,directory,config,state='recovered_local_evidence')


def read_manifest_segments(project_root, manifest_ref):
    """Read a stopped recorder phase without recovery or any media mutations.

    The API must independently re-probe/hash the returned rows before a draft
    CAS update. This lock prevents imports racing an active recorder/recovery.
    """
    root = _absolute_path_without_reparse(Path(project_root))
    path = safe_file(root,manifest_ref)
    if path.name != 'state.json':
        raise ValueError('Select a managed recorder state.json')
    directory, config = _load(root,path.parent.relative_to(root).as_posix())
    with _lock(directory):
        if path.stat().st_size > 4*1024*1024:
            raise ValueError('Recorder import metadata exceeds 4 MiB bound')
        state = _read(safe_file(directory,'state.json'))
        if state.get('state') not in {'source_eof_or_duration_limit','operator_stop',
                'recovered_local_evidence','interrupted_or_failed','disk_reserve_reached',
                'error_log_bound_reached','process_deadline','total_media_byte_limit','segment_byte_limit'}:
            raise ValueError('Recorder is active or has no importable completed phase')
        phase_id = state.get('phase_id')
        if not isinstance(phase_id,str) or str(UUID(phase_id)) != phase_id:
            raise ValueError('Recorder phase identity is missing')
        phase = _read(safe_file(directory,'history/'+phase_id+'.json'))
        if _json(phase) != _json(state):
            raise ValueError('Recorder current state differs from its preserved phase')
        if state.get('run_id') != config['run_id'] or state.get('config_sha256') != hashlib.sha256(_json(config)).hexdigest():
            raise ValueError('Recorder phase configuration binding changed')
        if state.get('timeline_mapping_warnings'):
            raise ValueError('Retained copy has a nonzero frame-PTS origin; source timeline mapping requires review before import')
        rows = state.get('recording_segments')
        if type(rows) is not list or len(rows)>10000:
            raise ValueError('Recorder import exceeds 10000 segments')
        seen=set()
        for row in rows:
            if type(row) is not dict or set(row)!={'id','path','sha256','started_at','duration_seconds'}:
                raise ValueError('Recorder import segment contract mismatch')
            if row['id'] in seen:
                raise ValueError('Duplicate recorder import identity')
            seen.add(row['id']);safe_file(root,row['path']);aware(row['started_at'])
        return state


def _limits(segment_seconds, max_seconds, min_free_bytes, max_bytes, max_segment_bytes):
    segment_seconds = finite(segment_seconds, strict_minimum=True)
    max_seconds = finite(max_seconds, strict_minimum=True)
    if not 1 <= segment_seconds <= 900 or max_seconds > 259200 or max_seconds/segment_seconds > MAX_SEGMENTS:
        raise ValueError('Segment duration 1..900s, run at most 72h and 20000 segments required')
    if type(min_free_bytes) is not int or min_free_bytes < 0:
        raise ValueError('Operator minimum free bytes must be a nonnegative integer')
    if any(type(value) is not int or value<=0 for value in (max_bytes,max_segment_bytes)):
        raise ValueError('Recorder byte limits must be positive integers')
    return segment_seconds, max_seconds


def _first_video_stream(info):
    streams = info.get('streams') if isinstance(info, dict) else None
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        raise ValueError('Cannot determine local video stream')
    return streams[0]


def preflight(project_root, *, min_free_bytes, bitrate_mbps=None, sample=None, margin_percent=20,
              segment_seconds=300, max_seconds=259200, max_bytes=DEFAULT_MAX_BYTES,
              max_segment_bytes=DEFAULT_MAX_SEGMENT_BYTES):
    """Estimate local storage from a supplied bitrate or an existing clip. No capture or disk writes."""
    root = _absolute_path_without_reparse(Path(project_root))
    segment_seconds, max_seconds = _limits(segment_seconds, max_seconds, min_free_bytes,
                                          max_bytes, max_segment_bytes)
    if (sample is None) == (bitrate_mbps is None):
        raise ValueError('Supply one local sample or one expected bitrate')
    margin = finite(margin_percent)
    basis = 'operator_mbps'
    if sample is not None:
        resolved, kind = validate_source(root, sample)
        if kind != 'existing_local_file_test':
            raise ValueError('Preflight accepts only a retained local video sample')
        probe = shutil.which('ffprobe')
        if not probe:
            raise ValueError('ffprobe is required for a local sample')
        try:
            data = subprocess.run([probe, '-v', 'error', '-protocol_whitelist', 'file',
                                   '-select_streams', 'v:0', '-show_entries', 'stream=duration:format=duration',
                                   '-of', 'json', resolved], capture_output=True, text=True, timeout=15, check=True)
            info = json.loads(data.stdout)
            raw_duration = _first_video_stream(info).get('duration')
            if raw_duration in (None, '', 'N/A'):
                raw_duration = info['format']['duration']
            if isinstance(raw_duration, bool):
                raise ValueError('Invalid video duration')
            duration = finite(float(raw_duration), strict_minimum=True)
        except (subprocess.SubprocessError, OSError, IndexError, ValueError, KeyError, TypeError, OverflowError) as error:
            raise ValueError('Cannot determine local video duration') from error
        bitrate_mbps = Path(resolved).stat().st_size * 8 / duration / 1_000_000
        basis = 'sample_file_bytes_including_container_and_other_streams'
    rate = finite(bitrate_mbps, strict_minimum=True)
    padded = finite(rate * 125_000 * (1 + margin / 100), strict_minimum=True)
    estimate = math.ceil(finite(padded * max_seconds))
    segment = math.ceil(padded * min(max_seconds, segment_seconds))
    free = shutil.disk_usage(root).free
    blockers = []
    if estimate + min_free_bytes >= free:
        blockers.append('insufficient_free_space_after_reserve')
    if estimate >= max_bytes:
        blockers.append('recorder_total_byte_limit')
    if segment >= max_segment_bytes:
        blockers.append('recorder_segment_byte_limit')
    return dict(state='blocked' if blockers else 'estimated_fit', blockers=blockers,
                capture_started=False, field_accepted=False, bitrate_mbps=rate, bitrate_basis=basis,
                margin_percent=margin, max_seconds=max_seconds, segment_seconds=segment_seconds,
                estimated_segments=math.ceil(max_seconds/segment_seconds), estimated_bytes=estimate,
                estimated_segment_bytes=segment, max_bytes=max_bytes, max_segment_bytes=max_segment_bytes,
                free_bytes=free, min_free_bytes=min_free_bytes, free_after_recording_bytes=free-estimate,
                note='Planning estimate only. Variable rates, keyframe delays and other disk writes can exceed it.')


def record(project_root, source, started_at, run_dir, *, segment_seconds=300,
            max_seconds=259200, min_free_bytes=0, realtime=False,
            max_bytes=DEFAULT_MAX_BYTES,max_segment_bytes=DEFAULT_MAX_SEGMENT_BYTES):
    root = _absolute_path_without_reparse(Path(project_root))
    resolved, kind = validate_source(root,source)
    origin = aware(started_at)
    segment_seconds, max_seconds = _limits(segment_seconds, max_seconds, min_free_bytes,
                                          max_bytes, max_segment_bytes)
    if type(realtime) is not bool or realtime and kind != 'existing_local_file_test':
        raise ValueError('Realtime file pacing is available only for existing local files')
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg or not shutil.which('ffprobe'):
        raise ValueError('Local ffmpeg and ffprobe are required')
    if shutil.disk_usage(root).free <= min_free_bytes:
        raise ValueError('Operator free-space reserve is not available')
    source_media=_inspect_copy_source(resolved,kind)
    directory = _directory(root,run_dir,create=True)
    config = {'schema_version':1,'run_id':str(uuid4()), 'source':source,'source_kind':kind,
        'source_sha256':digest_file(Path(resolved)) if kind=='existing_local_file_test' else None,
        'started_at':origin.isoformat(),'segment_seconds':segment_seconds,'max_seconds':max_seconds,
        'min_free_bytes':min_free_bytes,'realtime':realtime,
        'max_bytes':max_bytes,'max_segment_bytes':max_segment_bytes,
        'recording_mode':'codec_preserving_packet_copy','source_media':source_media,
        'segment_cut_policy':'target_duration_next_available_keyframe_not_exact_cut',
        'camera_autostart':False,'field_accepted':False}
    _write(directory/'job.json',config)
    with _lock(directory):
        _write(directory/'state.json',{'state':'recording',
            'config_sha256':hashlib.sha256(_json(config)).hexdigest(),'recording_segments':[]})
        args = [ffmpeg,'-hide_banner','-v','error','-n']
        if kind=='operator_invoked_loopback_rtsp':
            # Installed RTSP demuxer documents timeout in microseconds.
            args += ['-rtsp_transport','tcp','-timeout','10000000']
        if realtime:
            args += ['-re']
        args += ['-copyts','-start_at_zero','-i',resolved,'-t',str(max_seconds),'-map','0:v:0','-an',
            '-c:v','copy','-avoid_negative_ts','disabled',
            '-f','segment','-segment_time',str(segment_seconds),'-reset_timestamps','1',
            '-segment_format_options','avoid_negative_ts=disabled',
            '-segment_list','segments.csv','-segment_list_type','csv','segment-%06d.mp4']
        reason = 'source_eof_or_duration_limit'
        child = None; job = None
        with (directory/'ffmpeg-error.log').open('xb') as errors:
            try:
                child = subprocess.Popen(args,cwd=directory,stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,stderr=errors,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                job = ProcessJob(child)
                _write(directory/'state.json',{'state':'recording','owner_pid':os.getpid(),
                    'owned_child_pid':child.pid,'recording_segments':[],
                    'config_sha256':hashlib.sha256(_json(config)).hexdigest()})
                began = time.monotonic(); stop_at = None
                next_size_scan=began;size_bound=None
                while child.poll() is None:
                    stop_path = directory/'stop.json'
                    stop = stop_path.exists()
                    if stop:
                        marker = _read(safe_file(directory,'stop.json'))
                        if marker.get('run_id') != config['run_id']:
                            raise ValueError('Stop request belongs to another recording')
                    disk_low = shutil.disk_usage(root).free <= min_free_bytes
                    log_full = (directory/'ffmpeg-error.log').stat().st_size > MAX_METADATA
                    timed_out = time.monotonic()-began > max_seconds+30
                    if time.monotonic()>=next_size_scan:
                        sizes=[path.stat().st_size for path in directory.glob('segment-*.mp4')]
                        if sum(sizes)>=max_bytes:size_bound='total_media_byte_limit'
                        elif sizes and max(sizes)>=max_segment_bytes:size_bound='segment_byte_limit'
                        next_size_scan=time.monotonic()+0.5
                    if stop or disk_low or log_full or timed_out or size_bound:
                        if stop_at is None:
                            reason = ('operator_stop' if stop else 'disk_reserve_reached' if disk_low
                                      else 'error_log_bound_reached' if log_full else size_bound if size_bound else 'process_deadline')
                            child.stdin.write(b'q\n');child.stdin.flush(); stop_at=time.monotonic()
                        elif time.monotonic()-stop_at > 10:
                            child.terminate();reason += '_forced_child_termination';break
                    time.sleep(0.1)
                child.wait(timeout=10)
            except BaseException:
                if child is not None and child.poll() is None:
                    child.terminate()
                    try:child.wait(timeout=10)
                    except subprocess.TimeoutExpired:child.kill();child.wait(timeout=10)
                _reconcile(root,directory,config,state='interrupted_or_failed',
                           exit_code=child.returncode if child is not None else None)
                raise
            finally:
                if job is not None:
                    job.close()
                if child is not None and child.stdin is not None:
                    child.stdin.close()
        # Fast file EOF may occur between guard polls. Never return a successful
        # completion if its finalized bytes crossed the configured stop guard.
        final_sizes=[path.stat().st_size for path in directory.glob('segment-*.mp4')]
        if sum(final_sizes)>=max_bytes:reason='total_media_byte_limit'
        elif final_sizes and max(final_sizes)>=max_segment_bytes:reason='segment_byte_limit'
        result = _reconcile(root,directory,config,state=reason,exit_code=child.returncode)
        if child.returncode != 0:
            raise ValueError('Recorder child failed; retained evidence and gaps remain in state.json')
        if not result['recording_segments']:
            raise ValueError('Recorder retained no verified media; inspect state.json')
        if reason not in {'source_eof_or_duration_limit','operator_stop'}:
            raise ValueError('Recorder stopped at an operational guard; inspect state.json')
        return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root',type=Path,default=Path(__file__).resolve().parents[3])
    commands=parser.add_subparsers(dest='command',required=True)
    run=commands.add_parser('record');run.add_argument('--source',required=True)
    run.add_argument('--started-at',required=True);run.add_argument('--run-dir',required=True)
    plan=commands.add_parser('preflight',help='Estimate storage without starting the recorder')
    source=plan.add_mutually_exclusive_group(required=True)
    source.add_argument('--bitrate-mbps', type=float, help='Decimal megabits per second')
    source.add_argument('--sample', help='Existing local video relative to the project root')
    plan.add_argument('--margin-percent', type=float, default=20, help='Planning headroom, default 20 percent')
    for command in (run, plan):
        command.add_argument('--segment-seconds',type=float,default=300)
        command.add_argument('--max-seconds',type=float,default=259200)
        command.add_argument('--min-free-bytes',type=int,required=True)
        command.add_argument('--max-bytes',type=int,default=DEFAULT_MAX_BYTES,
            help='Technical media-byte stop guard, polled with bounded overshoot')
        command.add_argument('--max-segment-bytes',type=int,default=DEFAULT_MAX_SEGMENT_BYTES)
    run.add_argument('--realtime',action='store_true',help='Pace an existing file only; never loop it')
    for name in ('stop','recover'):
        commands.add_parser(name).add_argument('--run-dir',required=True)
    args=parser.parse_args(argv)
    try:
        if args.command=='preflight':
            result=preflight(args.project_root, bitrate_mbps=args.bitrate_mbps, sample=args.sample,
                             margin_percent=args.margin_percent, segment_seconds=args.segment_seconds,
                             max_seconds=args.max_seconds, min_free_bytes=args.min_free_bytes,
                             max_bytes=args.max_bytes, max_segment_bytes=args.max_segment_bytes)
            print(json.dumps(result,sort_keys=True))
            return 2 if result['blockers'] else 0
        if args.command=='record':
            result=record(args.project_root,args.source,args.started_at,args.run_dir,
                segment_seconds=args.segment_seconds,max_seconds=args.max_seconds,
                min_free_bytes=args.min_free_bytes,realtime=args.realtime,
                max_bytes=args.max_bytes,max_segment_bytes=args.max_segment_bytes)
        elif args.command=='stop':result=request_stop(args.project_root,args.run_dir)
        else:result=recover_recording(args.project_root,args.run_dir)
    except (ValueError,OSError,KeyError,TypeError) as error:
        print(json.dumps({'state':'failed','error':str(error)}));return 1
    print(json.dumps(result,sort_keys=True));return 0
