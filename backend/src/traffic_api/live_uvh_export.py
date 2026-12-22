"""Freeze one stopped host session for provisional review, without writing study data."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
import csv
from datetime import datetime, timedelta, timezone
from hashlib import file_digest
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory, TemporaryFile
from shutil import copyfileobj
from uuid import UUID

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import literal, select, union_all
from sqlalchemy.exc import SQLAlchemyError

from traffic_api.live_uvh_store import export_reason, read_events, read_votes, summarize_events
from traffic_api.live_uvh_spool import FrozenEvents, FrozenVotes, check_space, export_spool
from traffic_api.models import (
    AnalysisSession, Camera, CountingLine, ModelVersion, PassageCoverageBucket, PassageSession, Site,
    TurningConfiguration, TurningCoverageBucket, TurningSession,
)

LABELS = ('LV', 'MV', 'HV', 'MC', 'UNKNOWN', 'PENDING', 'UNAVAILABLE')
KINDS = ('passages', 'turns')
TITLE = 'Provisional live vehicle classes'
DISCLAIMER = 'Exploratory estimates only. Frame counts do not establish continuous coverage or field accuracy.'


def _utc(value):
    return value.astimezone(timezone.utc).isoformat()


def _coverage(db, sid):
    p, t = PassageCoverageBucket, TurningCoverageBucket
    passages = select(literal('passages'), p.line_id, p.bucket_start, p.frame_count).where(p.session_id == sid)
    turns = select(literal('turns'), t.configuration_id, t.bucket_start, t.analysed_frames).where(t.session_id == sid)
    rows = db.execute(union_all(passages, turns))
    return [dict(kind=k, geometry_id=str(g), start_utc=_utc(at), frames=count)
            for k, g, at, count in sorted(rows)]


def _availability(snapshot):
    """Do not turn the absence of a measurement into a zero traffic count."""
    result = {}
    seen = set()
    for row in snapshot['coverage']:
        if (row.get('kind') not in KINDS or type(row.get('frames')) is not int or row['frames'] < 1
                or not isinstance(row.get('geometry_id'), str) or not isinstance(row.get('start_utc'), str)):
            raise ValueError('Unreconciled coverage identity or frame count')
        stamp = datetime.fromisoformat(row['start_utc'])
        key = row['kind'], row['geometry_id'], stamp
        if (stamp.utcoffset() != timedelta(0) or stamp.minute % 15 or stamp.second or stamp.microsecond
                or key in seen):
            raise ValueError('Unreconciled coverage quarter or duplicate')
        seen.add(key)
    for kind in KINDS:
        covered = {r['geometry_id'] for r in snapshot['coverage'] if r['kind'] == kind and r['frames'] > 0}
        configured = set(snapshot['geometry_ids'][kind])
        if not covered <= configured or len(configured) != len(snapshot['geometry_ids'][kind]):
            raise ValueError('Unreconciled coverage geometry')
        result[kind] = ('unconfigured' if not configured else 'no_coverage' if not covered
                        else 'partial' if covered != configured else 'observed')
    return result


def _geometry_labels(db, lines, turns):
    result = {}
    for line in lines.context['lines'] if lines else ():
        item = db.get(CountingLine, UUID(line['id']))
        result[str(line['id'])] = dict(name=item.name, directions={
            'negative_to_positive': line['config']['positive_label'],
            'positive_to_negative': line['config']['negative_label']})
    if turns:
        item = db.get(TurningConfiguration, turns.configuration_id)
        labels = {a['key']: a['label'] for a in turns.config['approaches']}
        directions = {}
        for route in turns.config['routes']:
            start, end, turn = (route[k] for k in ('from_approach', 'to_approach', 'turn'))
            directions[f'{start}>{end}:{turn}'] = f'{labels[start]} to {labels[end]} ({turn})'
        result[str(turns.configuration_id)] = dict(name=item.name, directions=directions)
    return result


def _display(snapshot, row):
    geometry = snapshot.get('geometry_labels', {}).get(row.get('geometry_id'), {})
    return dict(geometry_name=geometry.get('name'), direction_name=geometry.get('directions', {}).get(row.get('direction')))


def freeze(journal, session_factory, camera_id, session_id, *, allow_incomplete=False, spool=None):
    """Freeze PG events/coverage in one read transaction, then one SQLite snapshot."""
    sid = UUID(session_id)
    with session_factory() as db:
        db.connection(execution_options={'isolation_level': 'REPEATABLE READ', 'postgresql_readonly': True})
        session = db.get(AnalysisSession, sid)
        if not session or session.camera_id != UUID(camera_id) or not session.ended_at:
            raise ValueError('A closed analysis session matching the selected camera is required')
        lines, turns = db.get(PassageSession, sid), db.get(TurningSession, sid)
        model = db.get(ModelVersion, session.model_version_id)
        camera = db.get(Camera, session.camera_id)
        site = db.get(Site, camera.site_id)
        if turns and turns.camera_id != session.camera_id:
            raise ValueError('Mismatched turning camera')
        facts = dict(
            camera_name=camera.name, site_name=site.name, site_id=str(site.id), site_timezone=site.timezone_name,
            geometry_labels=_geometry_labels(db, lines, turns),
            started_at=_utc(session.started_at), closed_at=_utc(session.ended_at),
            last_frame_id=session.last_frame_id, detector_sha256=model.weights_sha256 if model else None,
            end_reason=session.end_reason, detector_version_id=str(session.model_version_id),
            geometry_ids=dict(passages=[str(row['id']) for row in lines.context['lines']] if lines else [],
                              turns=[str(turns.configuration_id)] if turns else []),
            counting_context_sha256=lines.context_sha256 if lines else None,
            turning_config_sha256=turns.config_sha256 if turns else None,
            coverage=_coverage(db, sid),
        )
        events = read_events(db, camera_id, session_id, spool=spool)
    context, votes = read_votes(journal, camera_id, session_id, events, spool=spool)
    if not context:
        raise ValueError('No matching journaled live estimates for this camera and session')
    if context.get('camera_id') != camera_id or context.get('session_id') != session_id:
        raise ValueError('Mismatched journal scope')
    availability = _availability(facts)
    frames = Counter()
    for row in facts['coverage']:
        frames[row['kind'], row['geometry_id']] += row['frames']
    reason = export_reason(context, facts['last_frame_id'],
                           (frames[kind, gid] for kind, ids in facts['geometry_ids'].items() for gid in ids))
    if reason == 'journal_integrity_failed':
        raise ValueError('Class journal integrity check failed. Review is blocked even with --allow-incomplete.')
    complete = reason is None
    if reason == 'frame_mismatch':
        facts['frame_mismatch'] = True
    if not complete and not allow_incomplete:
        reason = 'Frame watermark or coverage mismatch' if facts.get('frame_mismatch') else 'Class journal incomplete or unsealed'
        raise ValueError(reason + '. Use --allow-incomplete for a watermarked review.')
    if spool is not None:
        spool.seal()
    raw = events if spool is None else spool.raw_events()
    snapshot = summarize_events(camera_id, session_id, raw, votes)
    snapshot.update(facts, schema_version=2, field_accepted=False, provisional=True,
                    complete=complete, availability=availability, context=context,
                    note=DISCLAIMER, votes=[votes[k] for k in sorted(votes)] if spool is None else spool.votes)
    if spool is not None:
        snapshot['events'] = spool
        return snapshot
    snapshot['events'] = []
    for row in events:
        kind, track, at, geometry, direction, event_id = row[:6]
        snapshot['events'].append(dict(
            kind=kind, source_track_id=track, observed_at=_utc(at), geometry_id=str(geometry),
            direction=direction, event_id=str(event_id), observed_label=row[6] if len(row) > 6 else None,
            study_class=votes.get(track, {}).get('study_class', 'UNAVAILABLE')))
    return snapshot


def _records(snapshot):
    """One set of rows used verbatim by all three renderers."""
    if _availability(snapshot) != snapshot['availability']:
        raise ValueError('Unreconciled coverage availability')
    context = snapshot['context']
    if (context.get('integrity') == 'failed' or context.get('session_id') != snapshot['session_id']
            or context.get('camera_id') != snapshot['camera_id']
            or (snapshot['complete'] and (context.get('integrity') != 'verified' or
                                          context.get('complete') is not True or snapshot.get('frame_mismatch')))):
        raise ValueError('Unreconciled journal receipt or scope')
    # The sealed spool already checks both uniqueness constraints and
    # rejects votes without events. Legacy mutable snapshots still need
    # independent checks of those invariants.
    spooled = (isinstance(snapshot['events'], FrozenEvents)
               and snapshot['events'].votes is snapshot['votes'])
    if spooled and not snapshot['events'].sealed:
        raise ValueError('Unsealed event spool')
    heads = {}
    for vote in snapshot['votes']:
        track = vote.get('source_track_id')
        if (type(track) is not int or track < 1 or track in heads or vote.get('study_class') not in LABELS[:-1]
                or vote.get('session_id') != snapshot['session_id']
                or vote.get('camera_id', snapshot['camera_id']) != snapshot['camera_id']):
            raise ValueError('Unreconciled journal vote or scope')
        if not spooled:
            heads[track] = vote['study_class']
    seen, expected_bins = set(), {}
    tracks = set()
    counts = {kind: Counter() for kind in KINDS}
    for event in snapshot['events']:
        kind, label, event_id = event['kind'], event['study_class'], event['event_id']
        track = event['source_track_id']
        if (kind not in KINDS or label not in LABELS or (kind, event_id) in seen or
                event['geometry_id'] not in snapshot['geometry_ids'][kind] or type(track) is not int or
                track < 1 or (not spooled and label != heads.get(track, 'UNAVAILABLE'))):
            raise ValueError('Unreconciled event identity, class or geometry')
        if not spooled:
            tracks.add(track)
            seen.add((kind, event_id))
        counts[kind][label] += 1
        counts[kind]['total'] += 1
        stamp = datetime.fromisoformat(event['observed_at'])
        if stamp.utcoffset() is None:
            raise ValueError('Unreconciled event timestamp')
        stamp = stamp.astimezone(timezone.utc)
        start = stamp.replace(minute=stamp.minute // 15 * 15, second=0, microsecond=0)
        key = (kind, event['geometry_id'], event['direction'], start.isoformat())
        expected_bins.setdefault(key, Counter())[label] += 1
    if not heads.keys() <= tracks:
        raise ValueError('Unreconciled journal votes outside selected events')
    for row in snapshot['intervals']:
        key = (row['kind'], row['geometry_id'], row['direction'], row['start_utc'])
        expected = expected_bins.pop(key, None)
        if expected is None or any(row[k] != expected[k] for k in LABELS):
            raise ValueError('Unreconciled class or interval assignment')
    if expected_bins:
        raise ValueError('Unreconciled missing intervals')
    result = []
    for kind in KINDS:
        totals = snapshot[kind]
        for key in ('total', *LABELS):
            expected = counts[kind][key]
            grouped = sum(row[key] for row in snapshot['intervals'] if row['kind'] == kind)
            if expected != totals[key] or grouped != totals[key]:
                raise ValueError('Unreconciled event and interval totals')
        status = snapshot['availability'][kind]
        measured = status == 'observed'
        result.append(dict(scope='session', kind=kind, status=status, **(totals if measured else {})))
    result.extend(dict(scope='interval', **row, **_display(snapshot, row)) for row in snapshot['intervals'])
    result.extend(dict(scope='coverage', **row, **_display(snapshot, row)) for row in snapshot['coverage'])
    metrics = context.get('metrics', {})
    picture = metrics.get('picture_quality', {})
    alerts = {r['start_utc']: r for r in picture.get('intervals', [])}
    # A complete outage can have no coverage or event row of its own.
    # Keep a separate time-only row rather than manufacturing a count.
    for start in sorted(alerts.keys() - {r.get('start_utc') for r in result}):
        result.append(dict(scope='quality', kind='picture', start_utc=start, status='review'))
    for row in result:
        if 'total' in row and sum(row[k] for k in LABELS) != row['total']:
            raise ValueError('Class buckets must sum to event count')
        if row['scope'] == 'session':
            issues = {issue for alert in alerts.values() for issue in alert['issues']}
            if metrics.get('gaps_over_500ms'):
                issues.add('gap')
            if picture.get('truncated'):
                issues.add('older intervals omitted')
            row.update(picture_issues=', '.join(sorted(issues)), max_gap_ms=metrics.get('max_gap_ms'),
                       impaired_ms=picture.get('impaired_ms') if picture.get('samples') else None)
        elif alert := alerts.get(row['start_utc']):
            row.update(picture_issues=', '.join(alert['issues']), max_gap_ms=alert['max_gap_ms'] or None,
                       impaired_ms=alert['impaired_ms'] if picture.get('samples') else None)
    return result


def _metadata(snapshot, digest):
    return dict(snapshot_sha256=digest, as_of=snapshot['as_of'], session_id=snapshot['session_id'],
                camera_id=snapshot['camera_id'], provisional=True, field_accepted=False,
                camera_name=_cell(snapshot.get('camera_name')), site_name=_cell(snapshot.get('site_name')),
                source='TEST ONLY' if snapshot.get('test_only') else 'Host camera',
                journal_status='complete' if snapshot['complete'] else 'INCOMPLETE')


def _cell(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def _event_files(folder, snapshot, digest):
    """Keep one row per event, including repeated crossings by the same track."""
    from .live_review_priority import EXTRA_COLUMNS, prioritize
    metadata = _metadata(snapshot, digest)
    evidence = snapshot.get('review_evidence')
    columns = ('event_id', 'kind', 'observed_at', 'geometry_id', 'geometry_name', 'direction', 'direction_name',
               'source_track_id', 'observed_label', 'detector_label_at_confirmation', 'class_at_confirmation',
               'confirmed_frame', 'source_seconds', 'review_flags',
               'study_class', 'revision', 'reason', 'supporting_views', 'epoch', 'frame_id',
               'elapsed_us', 'journaled_at')
    if evidence:
        columns += EXTRA_COLUMNS
    votes = snapshot['votes']
    if not isinstance(votes, FrozenVotes):
        votes = {row['source_track_id']: row for row in votes}
    count = 0
    replay = snapshot.get('replay') or {}
    nearby = {key for a,b,_ in replay.get('nearby_pairs') or [] for key in (a,b)}
    opposite = set(replay.get('opposite_direction_ids') or [])
    with ExitStack() as files, (folder / 'event_details.csv').open('w', encoding='utf-8-sig', newline='') as detail, \
            (folder / 'review_queue.csv').open('w', encoding='utf-8-sig', newline='') as queue:
        details, review = csv.writer(detail), csv.writer(queue)
        for writer in (details, review):
            writer.writerow([*columns, *metadata])
        prioritized = {}
        for event in snapshot['events']:
            vote = votes.get(event['source_track_id'])
            if event['study_class'] != (vote['study_class'] if vote else 'UNAVAILABLE'):
                raise ValueError('Unreconciled event and journal class')
            row = {**(vote or {'reason': 'no_unambiguous_revision'}), **event, **_display(snapshot, event)}
            key = f"{snapshot['session_id']}:{event['source_track_id']}"
            flags = []
            if event['study_class'] in ('UNKNOWN', 'PENDING', 'UNAVAILABLE'):
                flags.append('unresolved_class')
            if key in nearby:
                flags.append('nearby_crossing')
            if key in opposite:
                flags.append('opposite_directions')
            if evidence:
                row.update(evidence['opinions'].get(str(event['source_track_id']), {}))
                row['review_priority'] = prioritize(row, flags)
            row['review_flags'] = '|'.join(flags)
            values = [*(_cell(row.get(k)) for k in columns), *metadata.values()]
            details.writerow(values)
            if flags:
                # Maintain the stable sort within each priority without
                # retaining every full CSV row in memory.
                priority = row.get('review_priority', 0)
                if priority not in prioritized:
                    stream = files.enter_context(TemporaryFile(mode='w+', encoding='utf-8',
                                                               newline='', dir=folder.parent))
                    prioritized[priority] = stream, csv.writer(stream)
                prioritized[priority][1].writerow(values)
                count += 1
        for priority in sorted(prioritized):
            stream, _ = prioritized[priority]
            stream.seek(0)
            copyfileobj(stream, queue)
    return count


def _spreadsheets(folder, snapshot, digest, rows):
    columns = ['scope', 'kind', 'start_utc', 'geometry_id', 'direction', 'frames', *LABELS, 'total', 'status',
               'geometry_name', 'direction_name', 'picture_issues', 'impaired_ms', 'max_gap_ms']
    metadata = _metadata(snapshot, digest)
    with (folder / 'events.csv').open('w', encoding='utf-8-sig', newline='') as handle:
        output = csv.DictWriter(handle, fieldnames=[*columns, *metadata])
        output.writeheader()
        output.writerows({**{k: _cell(v) for k, v in row.items()}, **metadata} for row in rows)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'TEST ONLY - Provisional counts' if snapshot.get('test_only') else 'Provisional counts'
    if not snapshot['complete']:
        sheet.title = 'INCOMPLETE - ' + ('TEST ONLY' if snapshot.get('test_only') else 'Provisional')
    sheet.append(columns)
    for row in rows:
        sheet.append([_cell(row.get(key)) for key in columns])
    sheet.freeze_panes = 'C2'
    sheet.auto_filter.ref = sheet.dimensions
    summary = workbook.create_sheet('Snapshot')
    summary.append(['Measure', 'Value'])
    fields = ('started_at', 'closed_at', 'last_frame_id', 'end_reason', 'detector_version_id',
              'detector_sha256', 'counting_context_sha256', 'turning_config_sha256', 'availability',
              'site_id', 'site_timezone', 'frame_mismatch', 'source_sha256', 'observations_sha256', 'events_sha256')
    for key, value in {**metadata, 'note': DISCLAIMER, **snapshot['context'],
                       **{k: snapshot[k] for k in fields if k in snapshot}}.items():
        summary.append([key, _cell(value)])
    for key, value in snapshot.get('replay', {}).items():
        summary.append(['replay_' + key, _cell(value)])
    metrics = snapshot['context'].get('metrics') or {}
    quality = metrics.get('picture_quality') or {}
    if quality:
        for key in ('state', 'samples', 'impaired_ms', 'truncated'):
            if key in quality and (key != 'impaired_ms' or quality.get('samples')):
                summary.append(['picture_' + key, _cell(quality[key])])
        for key in ('max_gap_ms', 'gaps_over_500ms'):
            if key in metrics:
                summary.append([key, _cell(metrics[key])])
        summary.append(['picture_note', 'Check flagged video before using counts. Impaired time excludes gaps.'])
    event_widths = (14, 14, 30, 41, 27, 12, 9, 9, 9, 9, 14, 14, 18, 10, 22, 35, 46, 78, 20, 20)
    for tab, widths in [(sheet, event_widths), (summary, (33, 112))]:
        for index, width in enumerate(widths, 1):
            tab.column_dimensions[get_column_letter(index)].width = width
            cell = tab.cell(1, index)
            cell.fill = PatternFill('solid', fgColor='163E48')
            cell.font = Font(bold=True, color='FFFFFF')
    workbook.save(folder / 'events.xlsx')


def _pdf(path, snapshot, digest, rows):
    pdf = Canvas(str(path), pagesize=landscape(A4))
    title = f"TEST ONLY   {TITLE} ({snapshot['clip_seconds']} s replay)" if snapshot.get('test_only') else TITLE
    if not snapshot['complete']:
        title = 'INCOMPLETE   ' + title
    pdf.setTitle(title)
    geometries = sorted({row['geometry_id'] for row in rows if 'geometry_id' in row})
    names = {k: f'G{i}' for i, k in enumerate(geometries, 1)}
    metrics = snapshot['context'].get('metrics', {})
    picture = metrics.get('picture_quality', {})
    alerts = picture.get('intervals', [])
    gap = metrics.get('max_gap_ms')
    warning = bool(alerts or metrics.get('gaps_over_500ms') or picture.get('impaired_ms'))
    quality_note = (f"Longest source gap {gap} ms" if gap is not None else "Source gap data unavailable")
    quality_note += (f"    Suspected picture loss {picture['impaired_ms']} ms" if picture.get('samples')
                     else "    Picture checks unavailable")
    if warning:
        quality_note += "    Review coverage before using counts."

    def fit(value, width, size):
        text = ' '.join(value.split())
        if pdf.stringWidth(text, 'Helvetica', size) <= width:
            return text
        while text and pdf.stringWidth(text + '...', 'Helvetica', size) > width:
            text = text[:-1]
        return text + '...'

    def page(name):
        pdf.setFillColorRGB(.07, .21, .26)
        pdf.setFont('Helvetica-Bold', 18)
        pdf.drawString(25, 557, title)
        pdf.setFont('Helvetica', 10)
        site = f"{snapshot.get('site_name', '')} / {snapshot.get('camera_name', '')}"
        pdf.drawString(25, 537, fit(site, 265, 10))
        pdf.drawString(300, 537, DISCLAIMER)
        pdf.drawString(25, 520, f"Session {snapshot['session_id']}    Camera {snapshot['camera_id']}")
        pdf.drawString(25, 503, f"Snapshot {snapshot['as_of']}    All intervals are 15 minutes in UTC.")
        pdf.drawString(25, 486, 'Passages use crossing time. Turns use entry time. Coverage lists frames per geometry.')
        if warning:
            pdf.setFillColorRGB(.62, .24, .02)
        pdf.setFont('Helvetica-Bold', 9)
        pdf.drawRightString(810, 462, quality_note)
        pdf.setFillColorRGB(.07, .21, .26)
        pdf.setFont('Helvetica-Bold', 12)
        pdf.drawString(25, 462, name)
        pdf.setFont('Helvetica', 9)
        pdf.drawString(25, 20, f'Snapshot SHA-256   {digest}')
        pdf.drawRightString(810, 20, f'Page {pdf.getPageNumber()}')

    def cells(y, record, header=False):
        if header:
            pdf.setFillColorRGB(.07, .21, .26)
            pdf.rect(24, y - 5, 790, 17, fill=1, stroke=0)
            pdf.setFillColorRGB(1, 1, 1)
        else:
            pdf.setFillColorRGB(.07, .21, .26)
        pdf.setFont('Helvetica-Bold' if header else 'Helvetica', 8.5)
        for x, value in zip((28, 78, 130, 216, 251), record[:5]):
            pdf.drawString(x, y, value)
        for x, value in zip((397, 434, 471, 508, 545, 614, 675, 758, 807), record[5:]):
            pdf.drawRightString(x, y, str(value))

    def geometry_key(keys, top):
        pdf.setFont('Helvetica', 10)
        for i, key in enumerate(keys):
            pdf.drawString(25, top - i*16, names[key])
            pdf.drawString(100, top - i*16, key)
            name = snapshot.get('geometry_labels', {}).get(key, {}).get('name', '')
            pdf.drawString(340, top - i*16, fit(name, 455, 10))

    inline_key = (len(rows) - 1) % 24 + 1 + len(geometries) <= 20
    for start in range(0, len(rows), 24):
        page('Event counts and observed frames')
        cells(440, ['Scope', 'Kind', 'Start (UTC)', 'Key', 'Direction or route', 'Frames', *LABELS, 'Total'], True)
        section = rows[start:start+24]
        for i, row in enumerate(section):
            direction = row.get('direction', row.get('status', '')).replace('_', ' ').replace('>', ' to ')
            if ':' in direction:
                route, turn = direction.split(':', 1)
                direction = f'{route} ({turn})'
            cells(421 - i*16, [
                row['scope'].title(), row['kind'].title(), row.get('start_utc', '')[:16].replace('T', ' '),
                names.get(row.get('geometry_id'), ''), fit(row.get('direction_name') or direction.capitalize(), 113, 8.5),
                *[row.get(k, '') for k in ('frames', *LABELS, 'total')],
            ])
        if geometries and inline_key and start + len(section) == len(rows):
            key_y = 398 - 16 * len(section)
            pdf.setFont('Helvetica-Bold', 12)
            pdf.drawString(25, key_y, 'Geometry key')
            geometry_key(geometries, key_y - 22)
        pdf.setFont('Helvetica', 9)
        if start == 0 and snapshot.get('replay') and len(rows) + len(geometries) <= 13:
            replay = snapshot['replay']
            metrics = snapshot['context'].get('metrics', {})
            pdf.setFont('Helvetica-Bold', 12)
            pdf.drawString(25, 160, 'Replay quality checks')
            pdf.setFont('Helvetica', 10)
            def metric(data, key):
                return data[key] if data.get(key) is not None else 'unavailable'
            pdf.drawString(25, 140, f"Frames processed {metric(replay, 'processed')} of {metric(replay, 'source_frames')}"
                           f"     Replaced {metric(replay, 'replaced')}     Longest source gap {metric(replay, 'max_gap_ms')} ms"
                           f"     GPU samples dropped {metric(metrics, 'dropped')}")
            pdf.drawString(25, 122, f"Class known at confirmation for {metric(replay, 'labeled_at_confirmation')} crossings."
                           ' The table uses final estimates.')
            pdf.drawString(25, 104, f"Nearby pairs to inspect {len(replay.get('nearby_pairs') or [])}."
                           ' Review flagged events in review_queue.csv before adjusting any counts.')
            pdf.drawString(25, 86, 'Clip time is in event_details.csv. UTC timestamps refer to the simulation. Speed is uncalibrated.')
            pdf.setFont('Helvetica', 9)
        pdf.drawString(25, 36, 'LV light vehicle, MV medium vehicle, HV heavy vehicle, MC motorcycle. Unavailable means no unambiguous saved estimate.')
        pdf.showPage()
    for start in range(0, 0 if inline_key else len(geometries), 24):
        page('Geometry key')
        geometry_key(geometries[start:start+24], 438)
        pdf.showPage()
    for start in range(0, len(alerts), 21):
        page('Intervals requiring review')
        pdf.setFont('Helvetica', 10)
        pdf.drawString(25, 438, 'Picture loss measures sustained visual anomalies. Source gaps over 500 ms are reported separately.')
        pdf.drawString(25, 423, 'A camera-wide warning applies to all geometries. Blank counts do not establish zero traffic.')
        if picture.get('truncated'):
            pdf.drawString(25, 408, 'Only the 96 most recent affected intervals are shown.')
        pdf.setFont('Helvetica-Bold', 10)
        for x, label in ((25, 'Start (UTC)'), (170, 'Suspected issue'), (530, 'Picture loss (ms)'), (665, 'Longest gap >500 ms (ms)')):
            pdf.drawString(x, 387, label)
        pdf.setFont('Helvetica', 10)
        for i, alert in enumerate(alerts[start:start+21]):
            y = 369 - 15*i
            pdf.drawString(25, y, alert['start_utc'][:16].replace('T', ' '))
            pdf.drawString(170, y, fit(', '.join(alert['issues']), 350, 10))
            pdf.drawRightString(610, y, str(alert['impaired_ms']) if picture.get('samples') else '-')
            pdf.drawRightString(791, y, str(alert['max_gap_ms'] or '-'))
        pdf.showPage()
    pdf.save()


def _write_snapshot(snapshot, handle):
    """Match sorted compact JSON byte-for-byte, streaming large arrays."""
    def encode(item):
        return json.dumps(item, sort_keys=True, allow_nan=False, separators=(',', ':'))
    handle.write('{')
    for index, key in enumerate(sorted(snapshot)):
        if index:
            handle.write(',')
        handle.write(encode(key) + ':')
        value = snapshot[key]
        if isinstance(value, (FrozenEvents, FrozenVotes)):
            handle.write('[')
            for number, row in enumerate(value):
                if number:
                    handle.write(',')
                handle.write(encode(row))
            handle.write(']')
        else:
            json.dump(value, handle, sort_keys=True, allow_nan=False, separators=(',', ':'))
    handle.write('}')


def export(snapshot, output):
    """Write to a fresh directory. Publish only after all artifacts reconcile."""
    output = Path(output)
    if output.exists():
        raise FileExistsError('Choose a new output directory')
    rows = _records(snapshot)
    output.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(snapshot['events'], FrozenEvents):
        check_space(output.parent, 3 * snapshot['events'].path.stat().st_size)
    with TemporaryDirectory(dir=output.parent, prefix='.live-uvh-') as staging:
        directory = Path(staging) / 'package'
        directory.mkdir()
        with (directory / 'snapshot.json').open('w', encoding='utf-8') as handle:
            _write_snapshot(snapshot, handle)
        def checksum(item):
            with item.open('rb') as handle:
                return file_digest(handle, 'sha256').hexdigest()
        digest = checksum(directory / 'snapshot.json')
        flagged = _event_files(directory, snapshot, digest)
        _spreadsheets(directory, snapshot, digest, rows)
        _pdf(directory / 'events.pdf', snapshot, digest, rows)
        hashes = {item.name: checksum(item) for item in directory.iterdir()}
        manifest = dict(schema_version=2, provisional=True, field_accepted=False,
                        complete=snapshot['complete'], availability=snapshot['availability'],
                        event_count=len(snapshot['events']), review_queue_count=flagged,
                        test_only=snapshot.get('test_only', False), as_of=snapshot['as_of'],
                        camera_id=snapshot['camera_id'], session_id=snapshot['session_id'], sha256=hashes)
        if 'review_warning' in snapshot:
            manifest['review_warning'] = snapshot['review_warning']
        if 'review_evidence' in snapshot:
            manifest['review_only_evidence_sha256'] = snapshot['review_evidence']['sha256']
        (directory / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True, indent=2), encoding='utf-8')
        directory.rename(output)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--camera-id', type=UUID, required=True)
    parser.add_argument('--session-id', type=UUID, required=True)
    parser.add_argument('--output', type=Path, required=True, help='New directory for this frozen package')
    parser.add_argument('--journal', type=Path)
    parser.add_argument('--without-opinions', action='store_true',
                        help='Use only sealed original estimates, even if optional review evidence exists')
    parser.add_argument('--allow-incomplete', action='store_true',
                        help='Watermark and export an interrupted or legacy class journal for diagnosis')
    args = parser.parse_args(argv)
    from traffic_api.database import SessionLocal
    from traffic_api.settings import PROJECT_ROOT
    try:
        with TemporaryDirectory(prefix='live-uvh-') as tmp, export_spool(tmp) as spool:
            snapshot = freeze(args.journal or PROJECT_ROOT / 'data/live-uvh.sqlite3', SessionLocal,
                              str(args.camera_id), str(args.session_id), allow_incomplete=args.allow_incomplete,
                              spool=spool)
            evidence = PROJECT_ROOT / 'output/vision/live-review' / str(args.session_id) / 'uvh-review.ndjson'
            if evidence.is_file() and snapshot['complete'] and not args.without_opinions:
                from .live_review_priority import attach_review
                try:
                    attach_review(snapshot, evidence)
                except (ValueError, OSError, KeyError, TypeError) as exc:
                    raise ValueError('Cannot reconcile optional review evidence. '
                                     'Use --without-opinions for the original sealed estimates.') from exc
            manifest = export(snapshot, args.output)
    except (SQLAlchemyError, sqlite3.Error) as exc:
        raise SystemExit('Cannot read the host event database or live class journal.') from exc
    except (OSError, ValueError, OverflowError) as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(manifest, indent=2))
    return 0
