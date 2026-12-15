"""Reconciled draft deliverables from one read-only passage/TMD snapshot."""
from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from .contracts import aware, canonical, digest, validate_study
from .contracts import CLASSES
from .spool import SpoolReader, Summaries, VOLUME_COLUMNS, SOURCE_MAP_COLUMNS, file_hash, disk_preflight, durable_json, check_cancelled
from .spool import (SPEED_RAW_COLUMNS, SPEED_SUMMARY_COLUMNS, SPEED_GROUP_COLUMNS,
                    SPEED_TIME_BASIS, speed_summary_rows, SnapshotIntegrityError)
from .spool import speed_timing_diagnostic_rows, turning_key, turning_rows
from .speed_reports import (OBSERVATION_SPEED_RAW_COLUMNS, SPEED_TIMING_DIAGNOSTIC_COLUMNS,
    speed_time_basis, timing_report_metadata)

EXCEL_DATA_ROWS = 1048575  # one of Excel's 1,048,576 rows is the header
SPEED_TABLES = ('raw_speed_measurements','speed_summary','speed_status')


def _speed_status(snapshot, supplied=None, reader=None):
    """Derive bounded status from captured populations, never from legacy samples."""
    captured=reader is not None and 'speed_measurements' in reader.entries
    historical=(snapshot.get('storage')=='jsonl_spool' and snapshot.get('schema_version')==2)
    samples=reader.entries['speed_measurements']['rows'] if captured else None
    populations=reader.entries['speed_summary']['rows'] if captured else None
    state=('exploratory' if samples else 'empty') if captured else ('not_captured' if historical else 'blocked')
    status={'state':state,'source':'postgresql_speed_measurements','time_basis':speed_time_basis(4 if snapshot.get('schema_version')==4 else 3),
        'sample_count':samples,'population_count':populations,'summary_table':'speed_summary',
        'grouping_columns':list(SPEED_GROUP_COLUMNS),'percentile_convention':'linear_interpolation_(n-1)*0.85',
        'test_only':True,'field_accepted':False,
        'blockers':([] if captured else ['historical_speed_not_captured' if historical else 'postgres_snapshot_unavailable'])}
    timing=timing_report_metadata(snapshot,reader.entries['speed_timing_diagnostics']['rows'] if reader and snapshot.get('schema_version')==4 else None)
    status.update(timing)
    if supplied is not None:
        if type(supplied) is not dict:raise SnapshotIntegrityError('PostgreSQL speed metadata is malformed')
        for key in ('state','sample_count','population_count','time_basis','grouping_columns','percentile_convention','test_only','field_accepted',*timing):
            if key in supplied and supplied[key]!=status[key]:
                raise SnapshotIntegrityError('PostgreSQL speed metadata disagrees with retained snapshot')
        # Preserve bounded, source-specific reasons without accepting population arrays.
        blockers=supplied.get('blockers',status['blockers'])
        if type(blockers) is not list or len(blockers)>100 or any(type(item) is not str or len(item)>1000 for item in blockers):
            raise SnapshotIntegrityError('PostgreSQL speed blockers exceed metadata contract')
        status['blockers']=blockers
    return status


def spreadsheet_safe(value):
    """Preserve text while preventing CSV/Excel expression execution."""
    if value is None:return ''
    if isinstance(value,(dict,list)):value=json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False)
    if type(value) is str and value.lstrip().startswith(('=','+','-','@')):value="'"+value
    if type(value) is str and len(value)>32767:raise ValueError('Excel cell exceeds 32767 characters; complete export cannot be published')
    return value


def _rows(snapshot, key):
    rows=snapshot.get(key,[]) if snapshot else []
    if type(rows) is not list or len(rows)>100000:raise ValueError('Snapshot exceeds bounded row contract')
    if rows and not (type(snapshot.get('provenance')) is dict and snapshot['provenance'].get('authoritative') is True):
        raise ValueError('Source rows require an authoritative database snapshot')
    seen=set()
    for row in rows:
        if type(row) is not dict or not row.get('id') or row['id'] in seen:raise ValueError('Snapshot row identity conflict')
        seen.add(row['id'])
        if key in ('events','turning_events'):aware(row.get('occurred_at'))
        if key in ('events','turning_events') and row.get('study_class') is not None and row['study_class'] not in CLASSES:
            raise ValueError('Snapshot study_class must be accepted study code or null')
    return rows


def tables_for(study,evaluation):
    if study.get('schema_version')==3:
        raise SnapshotIntegrityError('Prototype tables require the retained PrototypeTables path')
    snapshot=evaluation.get('snapshot')
    events=_rows(snapshot,'events');turns=_rows(snapshot,'turning_events')
    assessments=_rows(snapshot,'assessments')
    zone=ZoneInfo(study['timezone'])
    volumes=[]
    for minutes in (15,60,1440):
        bins=Counter()
        for row in events:
            at=aware(row['occurred_at']).astimezone(zone)
            bucket=(at.date().isoformat() if minutes==1440 else at.replace(
                minute=(at.minute//minutes)*minutes,second=0,microsecond=0).isoformat())
            bins[bucket]+=1
        volumes.extend({'interval_minutes':minutes,'bucket_start_local':key,'observed_passages':value,
                        'coverage':'not_certified','timezone':study['timezone']} for key,value in sorted(bins.items()))
        if sum(bins.values())!=len(events):raise ValueError('Volume reconciliation failed')
    movement=Counter(turning_key(row) for row in turns)
    classes=Counter(row.get('study_class') or 'UNKNOWN' for row in events)
    if sum(movement.values())!=len(turns) or sum(classes.values())!=len(events):raise ValueError('Subtotal reconciliation failed')
    # No row for absent observation buckets: unknown coverage is never manufactured as zero.
    tables={
        'raw_passages':events,'raw_turning_events':turns,'raw_assessments':assessments,
        'volumes':volumes,
        'turning_summary':list(turning_rows(sorted(movement.items()))),
        'peak_eligibility':snapshot.get('peaks',[]) if snapshot and snapshot.get('peaks') else [
            {'period':period,'status':'no_candidate','observed_count':None,'window_start':None,'window_end':None,
             'reason':'Approved observation coverage and configured period evidence not supplied'} for period in ('am','pm','site')],
        'class_summary':[{'study_class':key,'observed_passages':value,'classifier_acceptance':'unverified'} for key,value in sorted(classes.items())],
        'reference_predictions':study['predictions'],'reference_inventory':study['references'],
        'recording_segments':study['recording_segments'],'calibrations':study['calibrations'],
        'speed_inputs':study['speed_samples'],
        'speed_results':[{'metric':key,'value':value} for key,value in evaluation.get('speed',{}).items() if key!='postgresql'],
        'raw_speed_measurements':[],'speed_summary':[],
        'speed_status':[_speed_status(snapshot or {})],
        'coverage_results':[{'metric':key,'value':value} for key,value in evaluation.get('recording',{}).items()],
        'blockers':[{'reason':value} for value in evaluation['blockers']],
    }
    return tables,{'passages':len(events),'turning_events':len(turns),'assessments':len(assessments),
                   'volume_totals_by_interval':{str(minutes):sum(row['observed_passages'] for row in volumes if row['interval_minutes']==minutes) for minutes in (15,60,1440)},
                   'class_total':sum(classes.values()),'turning_total':sum(movement.values()),
                   'missing_buckets_are_unknown':True,'coverage_certified':False}


def _columns(rows):
    return sorted({key for row in rows for key in row}) or ['status']


def _write_csv(path,rows):
    columns=_columns(rows)
    with path.open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=columns)
        writer.writeheader()
        for row in rows:writer.writerow({key:spreadsheet_safe(row.get(key)) for key in columns})


POINTS={'north':(150,55),'east':(245,150),'south':(150,245),'west':(55,150)}


def _route_layout(rows):
    result=[];unknown=[]
    for row in rows:
        parts=row['route'].split(':')
        if len(parts)!=3 or parts[0] not in POINTS or parts[2] not in POINTS or parts[1] not in ('left','through','right'):
            unknown.append(row);continue
        result.append({'from':parts[0],'to':parts[2],'turn':parts[1],'count':row['observed_turning_events']})
    return result,unknown


def _turning_sources(rows):
    groups=defaultdict(list)
    for row in rows:
        groups[(row.get('camera_id'),row.get('configuration_id'))].append(row)
    if not groups:
        yield 'No scoped turning events', []
    for (camera,config), selected in groups.items():
        index=selected[0].get('source_index',1)
        yield f'Turning source {index}   Camera {camera or "unavailable"}   Configuration {config or "unavailable"}', selected


def _diagram(path,rows):
    sources=list(_turning_sources(rows))
    height=750*len(sources)
    text=[f'<svg xmlns="http://www.w3.org/2000/svg" width="660" height="{height}" viewBox="0 0 660 {height}">',
          '<title>DRAFT turning movements by camera and configuration</title>',
          '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0 L10 5 L0 10Z" fill="#235b8e"/></marker></defs>']
    for index,(label,selected) in enumerate(sources):
        text.append(f'<g transform="translate(0,{index*750})">')
        text.extend(_source_diagram(label,selected))
        text.append('</g>')
    text.append('</svg>')
    path.write_text('\n'.join(text),encoding='utf-8')


def _source_diagram(label,rows):
    routes,unknown=_route_layout(rows)
    text=[
        '<desc>Configured compass positions are schematic, not geographically calibrated. Counts are observed source turning events, not complete survey volumes.</desc>',
        '<rect width="660" height="750" fill="white"/>',
        f'<text x="15" y="43" font-family="sans-serif" font-size="9">{escape(label)}</text>',
        '<text x="15" y="25" font-family="sans-serif" font-size="18">DRAFT — observed turning movement schematics</text>']
    for entry_index,entry in enumerate(POINTS):
        ox=10+(entry_index%2)*325;oy=55+(entry_index//2)*325
        text.append(f'<g transform="translate({ox},{oy})"><text x="10" y="10" font-family="sans-serif">Entry: {entry}</text>')
        text.append('<path d="M120 35 H180 V120 H265 V180 H180 V265 H120 V180 H35 V120 H120Z" fill="#f2f7f7" stroke="#cbd9dc"/>')
        for approach,(x,y) in POINTS.items():
            text.append(f'<circle cx="{x}" cy="{y}" r="6" fill="#235b8e"/><text x="{x-18}" y="{y+23 if approach=="south" else y-13}" font-family="sans-serif" font-size="11">{approach}</text>')
        visible=[row for row in routes if row['from']==entry]
        for index,row in enumerate(visible):
            sx,sy=POINTS[row['from']];ex,ey=POINTS[row['to']];q=150+(index-1)*20
            text.append(f'<path data-route="{entry}:{row["turn"]}:{row["to"]}" d="M{sx} {sy} Q{q} {q} {ex} {ey}" fill="none" stroke="#235b8e" stroke-width="2" marker-end="url(#arrow)"/>')
            text.append(f'<rect x="92" y="{112+index*25}" width="115" height="22" fill="white" opacity=".95"/><text x="99" y="{127+index*25}" font-family="sans-serif" font-size="12">{row["turn"]}: {row["count"]}</text>')
        if not visible:text.append('<text x="65" y="150" font-family="sans-serif" font-size="12">N/A — no scoped route rows</text>')
        text.append('</g>')
    text.append(f'<text x="15" y="725" font-family="sans-serif" font-size="11">Unmapped topology rows: {len(unknown)}. See turning summary tables. Missing periods are unknown.</text>')
    return text


def _pdf_diagram(rows):
    """Use the same route endpoints/curves as SVG and the incumbent React schematic."""
    import math
    from reportlab.graphics.shapes import Drawing,Group,Path as DrawPath,String,Polygon,Circle,Rect
    from reportlab.lib import colors
    routes,unknown=_route_layout(rows);drawing=Drawing(470,490)
    for entry_index,entry in enumerate(POINTS):
        group=Group();ox=5+(entry_index%2)*235;oy=255-(entry_index//2)*235
        group.add(String(10,290,'Entry: '+entry,fontSize=12))
        group.add(Rect(120,35,60,230,fillColor=colors.HexColor('#f2f7f7'),strokeColor=colors.lightgrey))
        group.add(Rect(35,120,230,60,fillColor=colors.HexColor('#f2f7f7'),strokeColor=colors.lightgrey))
        for approach,(x,y) in POINTS.items():
            group.add(Circle(x,300-y,5,fillColor=colors.HexColor('#235b8e')))
            group.add(String(x-17,300-y+12,approach,fontSize=10))
        visible=[row for row in routes if row['from']==entry]
        for index,row in enumerate(visible):
            sx,sy=POINTS[row['from']];ex,ey=POINTS[row['to']];q=150+(index-1)*20
            # Quadratic Bezier converted exactly to cubic control points.
            curve=DrawPath(strokeColor=colors.HexColor('#235b8e'),strokeWidth=2,fillColor=None)
            curve.moveTo(sx,300-sy);curve.curveTo(sx+2*(q-sx)/3,300-(sy+2*(q-sy)/3),ex+2*(q-ex)/3,300-(ey+2*(q-ey)/3),ex,300-ey);group.add(curve)
            vx=ex-q;vy=-(ey-q);norm=math.hypot(vx,vy)
            if norm:
                ux,uy=vx/norm,vy/norm
                group.add(Polygon([ex,300-ey,ex-9*ux+4*uy,300-ey-9*uy-4*ux,ex-9*ux-4*uy,300-ey-9*uy+4*ux],fillColor=colors.HexColor('#235b8e'),strokeColor=None))
            group.add(Rect(92,157-index*25,115,21,fillColor=colors.white,strokeColor=None))
            group.add(String(99,162-index*25,f'{row["turn"]}: {row["count"]}',fontSize=11))
        if not visible:group.add(String(65,150,'N/A: no scoped route rows',fontSize=10))
        group.scale(.75,.75);group.translate(ox/.75,oy/.75);drawing.add(group)
    drawing.add(String(5,8,f'Schematic only; unmapped topology rows: {len(unknown)}. Missing coverage remains unknown.',fontSize=8))
    return drawing


def _pdf(path,study,evaluation,tables,accounting):
    if study.get('schema_version')==3:
        raise SnapshotIntegrityError('Prototype PDF requires the versioned prototype renderer')
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle,PageBreak,KeepTogether
    styles=getSampleStyleSheet();story=[]
    styles.add(ParagraphStyle(name='StudyCell',parent=styles['BodyText'],fontSize=9,leading=12,spaceAfter=0))
    styles.add(ParagraphStyle(name='StudyHeader',parent=styles['StudyCell'],fontName='Helvetica-Bold'))
    def paragraph(value,style='BodyText'):
        item=Paragraph(escape(str(value)),styles[style]);spacing=Spacer(1,7)
        if style.startswith('Heading'):
            item.keepWithNext=True;spacing.keepWithNext=True
        story.append(item);story.append(spacing)
    paragraph('DRAFT — '+study['name'],'Title');paragraph(study['site']+' / '+study['timezone'])
    paragraph('Study '+study['study_id']+' revision '+str(study['revision']))
    paragraph('Study input SHA256: '+evaluation['input_sha256'])
    snapshot=evaluation.get('snapshot') or {}
    paragraph('Snapshot ID: '+str(snapshot.get('snapshot_id','inline fixture'))+' / SHA256: '+str(snapshot.get('manifest_sha256',snapshot.get('provenance',{}).get('snapshot_sha256','unavailable'))))
    paragraph('This package is a local reproducible snapshot, not accepted field results. Missing evidence is unknown. No full-period survey peak is certified.')
    paragraph('Selected passage occurrences: '+str(accounting['passages'])+'; turning records: '+str(accounting['turning_events'])+'; assessment records: '+str(accounting['assessments']))
    paragraph('Passage totals are selected event occurrences, not unique physical vehicles or a deduplicated site flow. Volume groups retain camera, line/revision, context and direction; overlapping sources remain separate. Source numbers in this PDF map to full UUIDs and hashes in volume_sources CSV/XLSX. All summary tables below are previews of at most 100 rows.')
    selection=study['source_selection']
    paragraph('Source window (UTC): '+(aware(selection['start']).isoformat() if selection['start'] else 'not selected')+' to '+(aware(selection['end']).isoformat() if selection['end'] else 'not selected'))
    paragraph('Selected cameras: '+(', '.join(selection['camera_ids']) or 'none'))
    paragraph('The following pages are summary previews. Full source UUIDs and editable populations are in study.xlsx and CSV parts; snapshot-manifest.json binds the retained local snapshot and detailed configuration/coverage provenance when supplied.')
    story.append(PageBreak())
    paragraph('Turning movement diagrams','Heading2')
    for label, selected in _turning_sources(tables['turning_summary']):
        paragraph(label)
        story.append(_pdf_diagram(selected))
    paragraph('Operator-labelled schematic; these positions are not calibrated geography and these observed counts are not certified survey peaks.')
    story.append(PageBreak())
    def readable(value):
        if value is None:return 'N/A'
        if type(value) is str:
            if len(value)>18 and value[4:5]=='-' and 'T' in value:
                try:return aware(value).astimezone(ZoneInfo(study['timezone'])).strftime('%d %b %Y<br/>%H:%M %z')
                except ValueError:pass
            return escape(value.replace('_',' '))
        return escape(str(value))
    def pdf_table(rows,columns,labels,widths):
        data=[[Paragraph(escape(label),styles['StudyHeader']) for label in labels]]
        data.extend([[Paragraph(readable(row.get(key)),styles['StudyCell']) for key in columns] for row in rows])
        table=Table(data,colWidths=widths,repeatRows=1,hAlign='LEFT');table.setStyle(TableStyle([
            ('BACKGROUND',(0,0),(-1,0),colors.HexColor('#e8eef6')),('VALIGN',(0,0),(-1,-1),'TOP'),
            ('LEFTPADDING',(0,0),(-1,-1),7),('RIGHTPADDING',(0,0),(-1,-1),7),
            ('TOPPADDING',(0,0),(-1,-1),6),('BOTTOMPADDING',(0,0),(-1,-1),6),
            ('GRID',(0,0),(-1,-1),0.3,colors.lightgrey)]));story.append(table);story.append(Spacer(1,12))
    layouts={
        'volumes':(['interval_minutes','source_display','direction','bucket_start_local','observed_passages','coverage'],['Interval (min)','Source / line revision','Direction','Local start','Passages','Coverage'],[45,75,85,110,55,80]),
        'turning_summary':(['source_index','route','observed_turning_events'],['Turning source','Configured route','Turning events'],[95,235,120]),
        'peak_eligibility':(['date','period','status','observed_count'],['Local date','Period','Eligibility','Count'],[100,65,205,80]),
        'class_summary':(['study_class','observed_passages','classifier_acceptance'],['Study class','Passages','Classifier acceptance'],[100,100,250]),
    }
    for name in ('volumes','turning_summary','peak_eligibility','class_summary'):
        paragraph(name.replace('_',' ').title(),'Heading2');rows=tables[name]
        if not rows:paragraph('N/A — no scoped source rows; this is not an observed zero.')
        else:
            columns,labels,widths=layouts[name]
            if name=='volumes':rows=[{**row,'source_display':f"Source {row['source_index']} / v{row['line_version']}" if 'source_index' in row else 'Inline fixture'} for row in rows]
            pdf_table(rows[:100],columns,labels,widths)
            if len(rows)>100:paragraph('PDF preview includes first 100 rows; all '+str(len(rows))+' rows are in editable CSV/XLSX.')
    if 'comparison_status' in tables:
        story.append(PageBreak())
        paragraph('Weekday / weekend observed-passage comparison','Heading2')
        policy=study['day_comparison'];status=tables['comparison_status'][0]
        paragraph('Explicit policy version '+str(policy['schema_version'])+' / SHA256: '+digest(policy))
        paragraph('ISO local weekdays '+str(policy['weekday_iso_days'])+'; weekend days '+str(policy['weekend_iso_days'])+'. Monday=1, Sunday=7. Timezone: '+study['timezone']+'.')
        paragraph('Partial / not certified. Means describe observed passage counts per contributing event-bearing date, not average complete-day traffic. Missing dates are unknown, never zero-filled. Different partial observation windows may not be comparable.')
        paragraph('Comparison status: '+status['state'].replace('_',' ')+'; '+status['reason'].replace('_',' ')+'. Verified full-day count is not established.')
        paragraph('Selected local dates: '+', '.join(status['selected_local_dates'])+'. Configured exclusions within selection: '+(', '.join(status['configured_excluded_local_dates_in_selection']) or 'none')+'.')
        pdf_table([{'metric':label,'value':value} for label,value in [
            ('Selected retained passage events',status['selected_passage_events']),
            ('Included passage events',status['included_passage_events']),
            ('Excluded passage events (retained, not zero)',status['excluded_passage_events']),
            ('Separate source populations',status['source_count'])]],['metric','value'],['Measure','Observed result'],[300,150])
        rows=tables['comparison_summary']
        if rows:
            paragraph('Preview of at most 100 source/day-kind rows; complete daily, summary, exclusion and binding data are in comparison CSV/XLSX. Source numbers map to full camera/line/revision/config/context/direction in volume_sources and comparison tables.')
            visible=[{**row,'source_display':f"Source {row['source_index']} / v{row['line_version']}"} for row in rows[:100]]
            pdf_table(visible,['source_display','day_kind','contributing_date_count','observed_passages','mean_observed_passages_per_contributing_date'],
                ['Source','Day kind','Date N','Observed sum','Mean per contributing date'],[75,70,55,95,155])
            for row in rows[:100]:
                if row['day_kind']!='weekday':continue
                def shown(value):return 'N/A' if value is None else str(value)
                paragraph('Source '+str(row['source_index'])+': '+row['status'].replace('_',' ')+'. Weekend minus weekday descriptive mean = '+shown(row['absolute_difference'])+'; relative change against weekday mean = '+shown(row['relative_change_percent'])+' percent (ratio '+shown(row['relative_change_ratio'])+'). '+row['comparison_reason'].replace('_',' ')+'.')
                paragraph('Unrepresented local dates (unknown): '+(', '.join(row['unrepresented_local_dates']) or 'none')+'. Selected / included / excluded events: '+str(row['selected_passages'])+' / '+str(row['included_passages'])+' / '+str(row['excluded_passages'])+'.')
        else:paragraph('No comparison source/day rows are available. This is not observed zero traffic.')
        paragraph('Interpretation: use these explicitly stated observed-date cohorts only; full-day or representative traffic conclusions require comparable observation evidence. Four-class and other field limitations remain unchanged.')
    speed_status_start=len(story)
    paragraph('Stored PostgreSQL speed — experimental','Heading2')
    pg=tables['speed_status'][0]
    observation=snapshot.get('schema_version')==4
    if observation:
        paragraph('Time basis: '+pg['time_basis']+'. Observation selection uses the mapped second chronological gate crossing (section traversal completion), inclusive start and exclusive end. The original created_at remains separate ingestion evidence.')
        paragraph('Observation selection: '+str(selection['start'] or 'not selected')+' <= observed_at < '+str(selection['end'] or 'not selected')+'. Precision: UTC microsecond, total-tick half-even. Submicrosecond values may quantize onto a boundary.')
        paragraph('UTC derives only from a retained declared source-PTS anchor. TEST_ONLY or recorded origins are declarations, not authenticated physical capture UTC, road-speed accuracy or field acceptance. Decode, receipt and emission time are not fallbacks.')
        scope=pg.get('diagnostic_scope')
        if scope:
            paragraph('Separate unknown-timing diagnostics: '+str(pg['diagnostic_unknown_count'])+' retained rows; '+scope['start']+' <= created_at < '+scope['end']+' for the selected cameras and all retained sessions. This is an ingestion-associated transaction-start interval, not an observation interval.')
            paragraph('Unknowns outside that diagnostic interval are uncounted. Diagnostic N is not observation-period unknown N, coverage or loss, and is never added to known sample N, mean or P85. Complete unknown identities/evidence/reasons are in speed_timing_diagnostics CSV/XLSX.')
        else:paragraph('Unknown-timing diagnostic universe is unavailable; no count or observation denominator is inferred.')
    else:
        paragraph('Time basis: '+SPEED_TIME_BASIS+'. Selection uses database created_at ingestion time, with an inclusive start and exclusive end. Source PTS supports elapsed-time arithmetic only; no trusted UTC observation-time mapping is available.')
        paragraph('Ingestion selection: '+str(selection['start'] or 'not selected')+' <= created_at < '+str(selection['end'] or 'not selected'))
    pdf_table([{'metric':label,'value':value} for label,value in [
        ('PostgreSQL evidence status',pg['state']),('Retained speed measurements',pg['sample_count']),
        ('Separate speed populations',pg['population_count']),('Speed type','section_average'),
        ('Sample unit','completed_vehicle_traversal'),('Percentile convention',pg['percentile_convention']),
        ('Test only',True),('Field accepted',False)]],['metric','value'],['Measure','Result'],[250,200])
    story[speed_status_start:]=[KeepTogether(story[speed_status_start:])]
    paragraph('Populations remain separate by camera, session, calculation SHA256 and direction. No pooled mean or p85 is calculated. Full SHA256 measurement IDs and complete evidence are in raw_speed_measurements CSV/XLSX; complete groups are in speed_summary. speed_status retains empty/unavailable status and the selection window.')
    speed_preview=tables['speed_summary']
    if speed_preview:
        paragraph('PostgreSQL population preview: first '+str(len(speed_preview))+' of '+str(pg['population_count'])+' populations; all populations are in CSV/XLSX.')
        # Keep complete group identifiers readable without narrowing them to ambiguous prefixes.
        for row in speed_preview:
            population_start=len(story)
            paragraph('Experimental - test only; not field accepted. Selected by mapped source traversal completion (UTC).' if observation else 'Experimental - test only; not field accepted. Selected by database ingestion time (UTC).')
            paragraph('Camera '+row['camera_id']+' / session '+row['session_id'])
            paragraph('Calculation SHA256: '+row['calculation_sha256'])
            pdf_table([row],['direction','sample_count','mean_kmh','p85_kmh'],
                ['Direction','Traversals','Mean (km/h)','p85 (km/h)'],[120,90,120,120])
            story[population_start:]=[KeepTogether(story[population_start:])]
    elif pg['state']=='empty':paragraph('No mapped speed measurements were captured in the selected observation window. This is empty known evidence, not zero speed or proof of complete coverage; separate unknown timing diagnostics remain disclosed.' if observation else 'No stored speed measurements were captured in the selected ingestion window. This is an empty speed population, not an observed zero speed.')
    else:paragraph('PostgreSQL speed evidence is unavailable or was not captured in this historical snapshot; legacy document samples do not substitute for it.')
    for reason in pg['blockers']:paragraph('PostgreSQL speed blocker: '+reason)
    paragraph('Legacy document speed and calibration','Heading2')
    paragraph('The following statistics describe only the separately supplied legacy document speed samples (speed_inputs / speed_results).')
    speed=evaluation.get('speed',{});recording=evaluation.get('recording',{})
    pdf_table([{'metric':label,'value':value} for label,value in [
        ('Evidence status',speed.get('state','not checked')),('Valid speed samples',speed.get('n')),
        ('Mean speed (km/h)',speed.get('mean_kmh')),('85th percentile (km/h)',speed.get('p85_kmh')),
        ('Excluded speed samples',len(speed.get('excluded',[]))),
        ('Calibration acceptance','Not independently accepted')]],['metric','value'],['Measure','Result'],[250,200])
    paragraph('Recording coverage','Heading2')
    pdf_table([{'metric':label,'value':value} for label,value in [
        ('Evidence status',recording.get('state','not checked')),('Required continuous duration (hours)',72),
        ('Scheduled duration (seconds)',recording.get('scheduled_seconds')),('Verified retained duration (seconds)',recording.get('retained_seconds')),
        ('Verified segments',len(recording.get('segments',[]))),('Explicit gaps',len(recording.get('gaps',[]))),
        ('72 continuous hours established',recording.get('continuous_72h',False)),
        ('Field acceptance','Not accepted')]],['metric','value'],['Measure','Result'],[250,200])
    paragraph('Full per-sample, segment, gap and blocker details are retained in evaluation.json and the speed / coverage CSV sheets.')
    paragraph('Outstanding acceptance gates','Heading2')
    for blocker in evaluation['blockers']:paragraph(blocker)
    reconciliation_start=len(story)
    paragraph('Raw / processed data and reconciliation','Heading2')
    paragraph('study.xlsx and CSV files contain raw source event UUIDs, speed measurement SHA256 IDs, processed tables and draft manifests. Turning diagram: turning-diagram.svg. Passage, turning and speed populations have separate grains and must not be added together.')
    pdf_table([{'measure':label,'count':value} for label,value in [
        ('Source passage records',accounting['passages']),('15-minute table total',accounting['volume_totals_by_interval']['15']),
        ('Hourly table total',accounting['volume_totals_by_interval']['60']),('Daily table total',accounting['volume_totals_by_interval']['1440']),
        ('Class summary total',accounting['class_total']),('Separate turning summary total',accounting['turning_total'])]],
        ['measure','count'],['Reconciliation check','Count'],[330,120])
    story[reconciliation_start:]=[KeepTogether(story[reconciliation_start:])]
    SimpleDocTemplate(str(path),pagesize=A4,title='DRAFT '+study['name'],author='Local Study Workbench').build(story)


def build_package(document,evaluation,destination,*,project_root=None,sheet_row_limit=EXCEL_DATA_ROWS):
    """Publish complete artifacts; six_outputs table targets are str or ordered list[str].

    A single part retains its legacy filename string. Sharded logical outputs list
    every generated part in the same order as their manifest tables[].parts.
    """
    study=validate_study(document)
    if study['schema_version']==3:
        from .prototype_reports import build_prototype_package
        return build_prototype_package(study,evaluation,destination,project_root=project_root,sheet_row_limit=sheet_row_limit)
    if evaluation.get('input_sha256')!=digest(study) or evaluation.get('study_id')!=study['study_id']:
        raise ValueError('Evaluation does not bind to this exact study revision')
    if len(canonical(evaluation))>64*1024*1024:raise ValueError('Evaluation exceeds 64 MiB bound')
    destination=Path(destination).absolute()
    from dataset_tools.paths import _absolute_path_without_reparse
    parent=_absolute_path_without_reparse(destination.parent)
    if destination.exists() or destination.is_symlink():raise FileExistsError('Package destination already exists')
    if type(sheet_row_limit) is not int or not 1<=sheet_row_limit<=EXCEL_DATA_ROWS:
        raise ValueError('Excel shard requires 1..1048575 data rows')
    temporary=Path(tempfile.mkdtemp(prefix='.study-package-',dir=parent))
    reader=None;summary=None;workbook=None;comparison=None;comparison_bindings=None
    try:
        snapshot=evaluation.get('snapshot') or {}
        if snapshot.get('storage')=='jsonl_spool':
            reader=SpoolReader(project_root,study,snapshot)
            disk_preflight(parent,sum(row['bytes'] for row in reader.entries.values())*4)
            summary=Summaries(temporary/'.aggregation.sqlite',study['timezone'])
            if study['schema_version']==2 and snapshot.get('provenance',{}).get('authoritative') is True:
                from .day_comparison import ComparisonAccumulator
                entry=reader.entries['events']
                comparison=ComparisonAccumulator(temporary/'.comparison.sqlite',study,snapshot,entry['sha256'],entry['rows'])
            for row in reader.rows('events'):
                summary.event(row)
                if comparison is not None:comparison.add_event(row)
            for row in reader.rows('turning_events'):summary.turn(row)
            summaries=summary.tables()
            # Base metadata/reference tables retain their established independent grains.
            tables,_=tables_for(study,{**evaluation,'snapshot':{'provenance':snapshot['provenance'],'peaks':snapshot['peaks']}})
            tables.update(summaries)
            tables['volume_sources']=[]  # complete iterator is supplied below, not a population list
            counts=snapshot['counts']
            accounting={'passages':counts['events'],'turning_events':counts['turning_events'],'assessments':counts['assessments'],
                'volume_totals_by_interval':summary.volume_totals(),
                'class_total':sum(row['observed_passages'] for row in tables['class_summary']),
                'turning_total':sum(row['observed_turning_events'] for row in tables['turning_summary']),
                'missing_buckets_are_unknown':True,'coverage_certified':False,
                'passage_grain':'selected_passage_events_not_unique_physical_vehicles_or_deduplicated_site_flow',
                'volume_group_columns':['camera_id','line_id','line_version','line_config_sha256','context_sha256','direction']}
            if any(value!=counts['events'] for value in [accounting['class_total'],*accounting['volume_totals_by_interval'].values()]) or accounting['turning_total']!=counts['turning_events']:
                raise ValueError('Complete snapshot subtotal reconciliation failed')
            # Verify every detailed provenance/analysis population too; consumed hashes are checked at EOF.
            for name in reader.entries:
                if name not in ('events','turning_events','assessments'):
                    for _ in reader.rows(name):pass
            shutil.copyfile(reader.directory/'manifest.json',temporary/'snapshot-manifest.json')
            if file_hash(temporary/'snapshot-manifest.json')!=snapshot['manifest_sha256']:raise ValueError('Snapshot manifest changed during export')
        else:
            tables,accounting=tables_for(study,evaluation)
            disk_preflight(parent)
        if study['schema_version']==2:
            from itertools import islice
            from .day_comparison import TABLE_NAMES as COMPARISON_TABLES, COLUMNS as COMPARISON_COLUMNS, unavailable_status
            if comparison is not None:
                comparison.finalize();comparison_bindings=comparison.bindings
                for name in COMPARISON_TABLES:tables[name]=list(islice(comparison.rows(name),100))
            else:
                comparison_bindings,status=unavailable_status(study,snapshot)
                tables.update(comparison_daily=[],comparison_summary=[],comparison_status=[status])
            accounting['day_comparison']={**comparison_bindings,**tables['comparison_status'][0]}
            if comparison is not None and accounting['day_comparison']['selected_passage_events']!=accounting['passages']:
                raise SnapshotIntegrityError('Comparison does not reconcile with the selected passage population')
        pg=_speed_status(snapshot,evaluation.get('speed',{}).get('postgresql'),reader)
        tables['speed_status']=[{**pg,'selection_camera_ids':study['source_selection']['camera_ids']}]
        observation=snapshot.get('schema_version')==4
        speed_tables=(*SPEED_TABLES,'speed_timing_diagnostics') if observation else SPEED_TABLES
        if observation:tables['speed_timing_diagnostics']=[]
        accounting['postgresql_speed']={key:pg[key] for key in ('state','sample_count','population_count','time_basis','test_only','field_accepted')}
        if observation:accounting['postgresql_speed'].update(timing_report_metadata(snapshot,pg['diagnostic_unknown_count']))
        speed_sample_total=0;speed_population_total=0;speed_diagnostic_total=0
        from openpyxl import Workbook
        workbook=Workbook(write_only=True)
        table_manifest=[];generated_parts=0
        for name,rows in tables.items():
            source={'raw_passages':'events','raw_turning_events':'turning_events','raw_assessments':'assessments',
                    'raw_speed_measurements':'speed_measurements','speed_summary':'speed_summary',
                    'speed_timing_diagnostics':'speed_timing_diagnostics'}.get(name)
            streamed=reader is not None and source in reader.entries
            entry=reader.entries[source] if streamed else None
            count=entry['rows'] if streamed else len(rows)
            columns=entry['columns'] if streamed else _columns(rows)
            iterator=reader.rows(source) if streamed else iter(rows)
            if name=='raw_speed_measurements':columns=list(OBSERVATION_SPEED_RAW_COLUMNS if observation else SPEED_RAW_COLUMNS)
            if name=='speed_timing_diagnostics':
                columns=list(SPEED_TIMING_DIAGNOSTIC_COLUMNS)
                if streamed:iterator=speed_timing_diagnostic_rows(reader)
            if name=='speed_summary':
                columns=list(SPEED_SUMMARY_COLUMNS)
                if streamed:iterator=speed_summary_rows(reader)
            if reader is not None and name=='volumes':
                entry=reader.entries['events'];count=summary.volume_count();columns=VOLUME_COLUMNS;iterator=summary.volume_rows()
            if reader is not None and name=='volume_sources':
                entry=reader.entries['events'];count=summary.source_count();columns=SOURCE_MAP_COLUMNS;iterator=summary.source_rows()
            if study['schema_version']==2 and name in COMPARISON_TABLES:
                columns=COMPARISON_COLUMNS[name]
                if comparison is not None:
                    entry=reader.entries['events'];source='events';streamed=True
                    count=comparison.count(name);iterator=comparison.rows(name)
            bindings={'snapshot_id':snapshot.get('snapshot_id'),'snapshot_sha256':snapshot.get('manifest_sha256'),'input_sha256':digest(study)} if reader else {}
            if study['schema_version']==2 and name in COMPARISON_TABLES:
                bindings=dict(comparison_bindings)
            if name in speed_tables:
                bindings.update({'snapshot_id':snapshot.get('snapshot_id'),'snapshot_sha256':snapshot.get('manifest_sha256'),
                    'input_sha256':digest(study),'selection_start_inclusive':study['source_selection']['start'],
                    'selection_end_exclusive':study['source_selection']['end']})
                if observation:
                    scope=pg['diagnostic_scope'] or {}
                    bindings.update({'speed_snapshot_schema_version':4,'snapshot_speed_time_basis':pg['time_basis'],
                        'speed_selected_instant':pg['selected_instant'],'speed_timing_precision':pg['timing_precision'],
                        'observation_selection_start_inclusive':study['source_selection']['start'],
                        'observation_selection_end_exclusive':study['source_selection']['end'],
                        'diagnostic_selection_start_inclusive':scope.get('start'),
                        'diagnostic_selection_end_exclusive':scope.get('end'),
                        'diagnostic_selection_time_basis':scope.get('time_basis'),
                        'diagnostic_session_scope':scope.get('session_scope'),
                        'diagnostics_not_observation_denominator':True,'diagnostic_scope_sha256':digest(scope) if scope else None})
            output_columns=list(bindings)+columns
            parts=[];part=0;total=0;handle=None;sheet=None;part_count=0
            def open_part():
                nonlocal handle,sheet,part,part_count,generated_parts
                part+=1;part_count=0
                generated_parts+=1
                if generated_parts>9900:raise ValueError('Package exceeds explicit CSV/shard-count bound')
                filename=f'{name}-{part:04d}.csv' if count>sheet_row_limit else name+'.csv'
                sheet_name=(name[:25]+f'_{part:04d}') if count>sheet_row_limit else name[:31]
                if len(parts)>=10000:raise ValueError('Package shard inventory exceeds metadata bound')
                handle=(temporary/filename).open('w',encoding='utf-8-sig',newline='')
                try:
                    csv_writer=csv.writer(handle);csv_writer.writerow(output_columns)
                    sheet=workbook.create_sheet(sheet_name);sheet.freeze_panes='A2';sheet.append(output_columns)
                except BaseException:
                    handle.close();raise
                parts.append({'name':filename,'rows':0,'sheet':sheet_name,'xlsx_data_rows':0})
                return csv_writer
            csv_writer=open_part()
            try:
                for row in iterator:
                    if part_count==sheet_row_limit:
                        handle.flush();os.fsync(handle.fileno());handle.close();csv_writer=open_part()
                    if total%512==0:disk_preflight(parent)
                    if name=='speed_summary':
                        speed_sample_total+=row['sample_count'];speed_population_total+=1
                        if len(tables['speed_summary'])<100:tables['speed_summary'].append(row)
                    if name=='speed_timing_diagnostics':speed_diagnostic_total+=1
                    values=[spreadsheet_safe(row.get(key)) for key in columns]
                    values=[spreadsheet_safe(value) for value in bindings.values()]+values
                    csv_writer.writerow(values);sheet.append(values);part_count+=1;total+=1
                    parts[-1]['rows']+=1;parts[-1]['xlsx_data_rows']+=1
                handle.flush();os.fsync(handle.fileno())
            finally:
                if handle is not None:handle.close()
            if total!=count:raise ValueError('CSV/XLSX population reconciliation failed')
            table_manifest.append({'name':name,'source_table':source if streamed else ('events' if reader and name in ('volumes','volume_sources') else None),'source_rows':count,
                'source_population_rows':entry['rows'] if entry is not None else count,
                'source_sha256':entry['sha256'] if entry is not None else digest(rows),'columns':output_columns,'parts':parts})
            if len(canonical(table_manifest))>4*1024*1024:raise ValueError('Package table metadata exceeds 4 MiB bound')
        if pg['sample_count'] is not None and (speed_sample_total!=pg['sample_count'] or speed_population_total!=pg['population_count']):
            raise SnapshotIntegrityError('Complete PostgreSQL speed population reconciliation failed')
        if observation and pg['diagnostic_unknown_count'] is not None and speed_diagnostic_total!=pg['diagnostic_unknown_count']:
            raise SnapshotIntegrityError('Complete timing diagnostic population reconciliation failed')
        if reader:
            metadata=workbook.create_sheet('snapshot_binding');metadata.append(['snapshot_id','snapshot_sha256','input_sha256'])
            metadata.append([snapshot['snapshot_id'],snapshot['manifest_sha256'],digest(study)])
        workbook.save(temporary/'study.xlsx')
        if summary is not None:
            summary.close();summary=None;(temporary/'.aggregation.sqlite').unlink()
        if comparison is not None:
            comparison.close();comparison=None;(temporary/'.comparison.sqlite').unlink()
        _diagram(temporary/'turning-diagram.svg',tables['turning_summary'])
        _pdf(temporary/'report.pdf',study,evaluation,tables,accounting)
        for name,value in [('study.json',study),('evaluation.json',evaluation),('reconciliation.json',accounting)]:
            (temporary/name).write_bytes(canonical(value))
        if study['schema_version']==2:
            (temporary/'comparison-policy.json').write_bytes(canonical(study['day_comparison']))
        files=[]
        for path in sorted(temporary.iterdir()):
            with path.open('r+b') as handle:os.fsync(handle.fileno())
            files.append({'name':path.name,'bytes':path.stat().st_size,'sha256':file_hash(path)})
        if len(files)>10000:raise ValueError('Package file inventory exceeds 10000-file bound')
        def table_output(name):
            parts=next(table['parts'] for table in table_manifest if table['name']==name)
            names=[part['name'] for part in parts]
            return names[0] if len(names)==1 else names
        six_outputs={'volume_tables':table_output('volumes'),'turning_diagram':'turning-diagram.svg',
            'class_summary':table_output('class_summary'),'speed_results':table_output('speed_results'),
            'final_pdf':'report.pdf','editable_data':'study.xlsx'}
        speed_outputs={name:table_output(name) for name in speed_tables}
        comparison_outputs={name:table_output(name) for name in COMPARISON_TABLES} if study['schema_version']==2 else {}
        generated_names={file['name'] for file in files}
        for target in [*six_outputs.values(),*speed_outputs.values(),*comparison_outputs.values()]:
            if any(name not in generated_names for name in ([target] if isinstance(target,str) else target)):
                raise ValueError('Logical output does not resolve to a generated artifact')
        manifest={'schema_version':1,'study_id':study['study_id'],'revision':study['revision'],
            'state':'draft','field_acceptance':False,'input_sha256':digest(study),
            'snapshot_id':snapshot.get('snapshot_id'),'snapshot_sha256':snapshot.get('manifest_sha256',digest(evaluation.get('snapshot'))),'evaluation_sha256':digest(evaluation),
            'data_kind':study['data_kind'],'source':'read_only_postgres_snapshot' if (evaluation.get('snapshot') or {}).get('provenance',{}).get('authoritative') is True else 'no_authoritative_snapshot',
            'created_at':datetime.now(timezone.utc).isoformat(),'files':files,'reconciliation':accounting,'tables':table_manifest,
            'six_outputs':six_outputs,'speed_outputs':speed_outputs,
            'limitations':['DRAFT: acceptance gates remain open. Diagram arrows show configured route labels, not calibrated road geometry.',
                           'Only observed buckets are listed; omitted periods have unknown coverage. No certified AM/PM/site peak.',
                           'All manual reference predictions are evaluation inputs and never replace authoritative passage totals.']}
        if observation:
            manifest['speed_timing']={'schema_version':1,'snapshot_schema_version':4,'time_basis':pg['time_basis'],
                'known_sample_count':pg['sample_count'],'known_population_count':pg['population_count'],
                **timing_report_metadata(snapshot,pg['diagnostic_unknown_count'])}
        if study['schema_version']==2:
            manifest['comparison_outputs']=comparison_outputs
            manifest['day_comparison']={**comparison_bindings,'schema_version':1,'policy_file':'comparison-policy.json',
                'state':tables['comparison_status'][0]['state'],'coverage':tables['comparison_status'][0]['coverage']}
        durable_json(temporary/'manifest.json',manifest)
        if destination.exists():raise FileExistsError('Package destination already exists')
        check_cancelled()
        os.rename(temporary,destination)
        return manifest
    except BaseException:
        if summary is not None:summary.close()
        if comparison is not None:comparison.close()
        if workbook is not None:
            # Close write-only XML streams and discard only this invocation's scratch files.
            for sheet in workbook.worksheets:
                if not sheet.closed:sheet.close()
                if sheet._writer and os.path.exists(sheet._writer.out):sheet._writer.cleanup()
        if temporary.exists():shutil.rmtree(temporary)
        raise
