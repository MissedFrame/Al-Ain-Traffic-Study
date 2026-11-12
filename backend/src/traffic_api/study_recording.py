"""Finite CPU file recording and evidence-backed observation coverage.

Nothing in this module opens a camera. Duration is measured from retained media,
not inferred from a requested run length or a declaration in a study draft.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

from dataset_tools.paths import safe_file, _absolute_path_without_reparse


def aware(value):
    if not isinstance(value, str):
        raise ValueError('An aware ISO timestamp is required')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError('Timestamp must include an offset')
    return result.astimezone(timezone.utc)


def finite(value, *, minimum=0, strict_minimum=False):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('A finite number is required')
    if value < minimum or (strict_minimum and value == minimum):
        raise ValueError('Number is outside its allowed range')
    return float(value)


def digest_file(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def probe_media(path: Path, *, timeout=120):
    """Probe and decode every video frame, bounded by a process timeout.

    A timeout/decoding failure is invalid evidence, never assumed coverage.
    Reported duration includes the container's final frame duration.
    """
    ffprobe = shutil.which('ffprobe')
    ffmpeg = shutil.which('ffmpeg')
    if not ffprobe or not ffmpeg:
        raise ValueError('Local ffprobe and ffmpeg are required')
    try:
        result = subprocess.run([ffprobe, '-v', 'error', '-select_streams', 'v:0',
            '-show_entries', 'stream=width,height,codec_name,duration,nb_frames:format=duration',
            '-of', 'json', str(path)], capture_output=True, text=True, timeout=timeout, check=True)
        data = json.loads(result.stdout)
        streams = data.get('streams', [])
        if not streams:
            raise ValueError('No video stream')
        duration = finite(float(streams[0].get('duration') or data['format']['duration']), strict_minimum=True)
        subprocess.run([ffmpeg, '-v', 'error', '-xerror', '-threads', '1', '-i', str(path),
            '-map', '0:v:0', '-an', '-f', 'null', '-'], capture_output=True,
            timeout=timeout, check=True)
        pts_result = subprocess.run([ffprobe, '-v', 'error', '-select_streams', 'v:0',
            '-read_intervals', '%+#100001', '-show_frames',
            '-show_entries', 'frame=best_effort_timestamp_time', '-of', 'json', str(path)],
            capture_output=True, text=True, timeout=timeout, check=True)
        frames = json.loads(pts_result.stdout).get('frames', [])
        if not 1 <= len(frames) <= 100000:
            raise ValueError('Retained segment exceeds bounded 100000-frame PTS inspection')
        pts = [float(row['best_effort_timestamp_time']) for row in frames]
        if any(not math.isfinite(value) for value in pts) or any(b <= a for a,b in zip(pts,pts[1:])):
            raise ValueError('Retained video PTS must increase strictly')
        deltas = sorted(b-a for a,b in zip(pts,pts[1:]))
    except (subprocess.SubprocessError, OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('Media probe or full decode failed') from exc
    return {'duration_seconds': duration, 'width': streams[0]['width'],
            'height': streams[0]['height'], 'codec': streams[0]['codec_name'],
            'verification': 'ffprobe_and_full_video_decode', 'size_bytes': path.stat().st_size,
            'sha256': digest_file(path), 'pts_frame_count':len(pts),
            'first_pts_seconds':pts[0], 'last_pts_seconds':pts[-1],
            'max_pts_gap_seconds':max(deltas) if deltas else None,
            'median_pts_gap_seconds':deltas[len(deltas)//2] if deltas else None,
            'source_clock_mapping':'operator_asserted_origin_not_independently_verified',
            'continuity_acceptance':'no_approved_internal_gap_tolerance'}


def record_local_file(project_root, source, started_at, duration_seconds, *, study_id):
    """Losslessly retain finite H264/AV1-in-MP4 video; never silently transcode.

    Packet copying can end at a codec packet boundary. The retained duration and
    PTS are measured from the result instead of promising the requested cutoff.
    """
    root = _absolute_path_without_reparse(Path(project_root))
    source_path = safe_file(root, source)
    start = aware(started_at)
    duration = finite(duration_seconds, strict_minimum=True)
    if duration > 300:
        raise ValueError('A finite recording is limited to 300 seconds')
    ffprobe = shutil.which('ffprobe')
    ffmpeg = shutil.which('ffmpeg')
    if not ffprobe or not ffmpeg:
        raise ValueError('Local ffprobe and ffmpeg are required')
    if source_path.suffix.lower() != '.mp4':
        raise ValueError('Lossless finite retention requires H264 or AV1 video in MP4; implicit transcoding is disabled')
    try:
        inspected = subprocess.run([ffprobe,'-v','error','-select_streams','v:0',
            '-show_entries','stream=codec_name:format=format_name','-of','json',str(source_path)],
            capture_output=True,text=True,timeout=15,check=True)
        media = json.loads(inspected.stdout)
        if (not media.get('streams') or media['streams'][0].get('codec_name') not in {'h264','av1'}
                or 'mp4' not in media.get('format',{}).get('format_name','').split(',')):
            raise ValueError('Lossless finite retention requires H264 or AV1 video in MP4; implicit transcoding is disabled')
    except (subprocess.SubprocessError,OSError,json.JSONDecodeError,TypeError,KeyError) as exc:
        raise ValueError('Local finite recording source inspection failed') from exc
    # Canonical UUID prevents file or directory selection through study_id.
    from uuid import UUID
    if str(UUID(study_id)) != study_id:
        raise ValueError('Study ID must be a canonical UUID')
    target_dir = root / 'data' / 'studies' / study_id / 'recordings'
    target_dir.mkdir(parents=True, exist_ok=True)
    _absolute_path_without_reparse(target_dir)
    segment_id = str(uuid4())
    target = target_dir / (segment_id + '.mp4')
    temporary = target_dir / (segment_id + '.partial.mp4')
    try:
        subprocess.run([ffmpeg, '-v', 'error', '-xerror', '-nostdin', '-n',
            '-copyts', '-start_at_zero', '-i', str(source_path), '-t', str(duration), '-map', '0:v:0',
            '-an', '-c:v', 'copy', '-movflags', '+faststart', str(temporary)],
            capture_output=True, timeout=30, check=True)
        evidence = probe_media(temporary)
        temporary.rename(target)
    except (subprocess.SubprocessError, OSError) as exc:
        raise ValueError('Finite local-file recording failed; draft was not changed') from exc
    finally:
        temporary.unlink(missing_ok=True)
    return {'id': segment_id, 'path': target.relative_to(root).as_posix(),
            'sha256': evidence['sha256'], 'started_at': start.isoformat(),
            'duration_seconds': evidence['duration_seconds']}


def compute_recording(document, project_root):
    survey = document['survey']
    result = {'state': 'blocked', 'field_accepted': False,
              'required_hours': 72, 'scheduled_seconds': None, 'retained_seconds': 0.0,
              'gaps': [], 'segments': [], 'invalid_segments': [],
              'continuous_72h': False, 'timeline_extent_complete':False,
              'overlap_seconds':0.0, 'segment_boundaries':[], 'blockers': []}
    start = aware(survey['start']) if survey.get('start') else None
    end = aware(survey['end']) if survey.get('end') else None
    if (start is None) != (end is None) or (start and end <= start):
        raise ValueError('Survey start/end must be an ordered aware pair')
    intervals = []
    root = Path(project_root)
    for segment in document['recording_segments']:
        try:
            if set(segment) != {'id', 'path', 'sha256', 'started_at', 'duration_seconds'}:
                raise ValueError('Recording segment fields do not match schema')
            declared = finite(segment['duration_seconds'], strict_minimum=True)
            segment_start = aware(segment['started_at'])
            path = safe_file(root, segment['path'])
            evidence = probe_media(path)
            if evidence['sha256'] != segment['sha256']:
                raise ValueError('Recording hash mismatch')
            if abs(evidence['duration_seconds'] - declared) > 0.001:
                raise ValueError('Declared recording duration differs from retained media')
            segment_end = segment_start + timedelta(seconds=evidence['duration_seconds'])
            result['segments'].append({'id': segment['id'], 'start': segment_start.isoformat(),
                'end': segment_end.isoformat(), **evidence})
            if start:
                left, right = max(start, segment_start), min(end, segment_end)
            else:
                left, right = segment_start, segment_end
            if right > left:
                intervals.append((left, right))
        except (OSError, ValueError, TypeError, KeyError) as error:
            result['invalid_segments'].append({'id': segment.get('id'), 'reason': str(error)})
    merged = []
    result['overlap_seconds'] = sum((right-left).total_seconds() for left,right in intervals)
    for left, right in sorted(intervals):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    result['retained_seconds'] = sum((right-left).total_seconds() for left, right in merged)
    result['overlap_seconds'] -= result['retained_seconds']
    result['segment_boundaries'] = [{'previous_end':first[1].isoformat(), 'next_start':second[0].isoformat(),
        'gap_seconds':(second[0]-first[1]).total_seconds()} for first,second in zip(sorted(intervals),sorted(intervals)[1:])]
    if start:
        result['scheduled_seconds'] = (end-start).total_seconds()
        cursor = start
        for left, right in merged:
            if left > cursor:
                result['gaps'].append({'start': cursor.isoformat(), 'end': left.isoformat(),
                                      'seconds': (left-cursor).total_seconds()})
            cursor = max(cursor, right)
        if cursor < end:
            result['gaps'].append({'start': cursor.isoformat(), 'end': end.isoformat(),
                                  'seconds': (end-cursor).total_seconds()})
        result['timeline_extent_complete'] = (result['scheduled_seconds'] >= 72*3600
            and not result['gaps'] and not result['invalid_segments'])
    if not start:
        result['blockers'].append('survey_interval_missing')
    if not result['segments']:
        result['blockers'].append('no_verified_retained_recordings')
    if result['invalid_segments']:
        result['blockers'].append('invalid_retained_recordings')
    if not result['continuous_72h']:
        result['blockers'].append('continuous_72h_not_established')
    if not survey.get('approved_by') or not survey.get('approved_at'):
        result['blockers'].append('survey_approval_missing')
    if document['data_kind'] != 'real':
        result['blockers'].append('synthetic_mechanics_only')
    # Approvals are operator-entered claims, not independently authenticated signoff.
    result['blockers'].append('field_acceptance_requires_independent_review')
    result['blockers'].append('source_clock_mapping_and_internal_gap_policy_unverified')
    result['state'] = 'verified_local_evidence' if result['segments'] and not result['invalid_segments'] else 'blocked'
    return result


def operational_preflight(project_root, document, recording):
    root = Path(project_root)
    free = shutil.disk_usage(root).free
    retained = sum(row['size_bytes'] for row in recording['segments'])
    seconds = sum(row['duration_seconds'] for row in recording['segments'])
    # Extrapolation is an estimate from actual encoded test files, not a promise.
    estimate = retained / seconds * 72 * 3600 if seconds else None
    return {'capture_started': False, 'free_bytes': free,
        'estimated_72h_bytes_at_observed_encoding': estimate,
        'storage_estimate_scope': 'observed_local_segments_only',
        'storage_budget_sufficient_at_observed_encoding': None if estimate is None else free >= estimate,
        'ffmpeg_available': shutil.which('ffmpeg') is not None,
        'ffprobe_available': shutil.which('ffprobe') is not None,
        'recovery_exercise': 'not_executed', 'survey_acceptance': 'blocked',
        'blockers': recording['blockers']}
