"""CPU-only, read-only CVAT video annotation and human-review checks.

This module never decodes video, interpolates boxes, runs a detector, or asserts
that a reviewer actually inspected a scene. Human review fields are auditable
local declarations; geometry checks refer to declared source dimensions.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET

from .paths import safe_file
from .validation import (GENERIC_LABELS, HUMAN_LABEL_STATUSES, STUDY_CLASSES,
                         file_sha256, strict_json_object, validate_dataset)

XML_PATH = 'annotations/cvat_video.xml'
BINDINGS_PATH = 'annotations/task_bindings.jsonl'
REVIEW_PATH = 'annotations/adjudication.jsonl'
CROP_PATH = 'exports/track_crops.jsonl'
MAX_XML_BYTES = 16 * 1024 * 1024
MAX_JSONL_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_RECORDS = 100_000
MAX_XML_NODES = 500_000
MAX_XML_DEPTH = 32
ATTRIBUTES = frozenset({'study_class', 'human_label_status', 'taxonomy_version',
                        'physical_vehicle_group_id', 'visual_subtype',
                        'ambiguity_reason', 'visibility', 'truncation'})
REVIEW_KEYS = frozenset({'schema_version', 'dataset_version', 'taxonomy_version',
    'review_record_id', 'cvat_task_id', 'cvat_track_id', 'annotator', 'reviewer',
    'reviewed_at', 'initial_study_class', 'independent_study_class',
    'final_study_class', 'final_status', 'reason', 'blind_review',
    'boxes_reviewed', 'full_scene_reviewed', 'identity_reviewed'})
REVIEW_OPTIONAL = frozenset({'adjudicator', 'adjudicated_at'})
_ID = re.compile(r'[a-z0-9](?:[a-z0-9._-]{0,126}[a-z0-9])?\Z')


def _slug(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value)) and '..' not in value


def _text(value: Any, maximum: int = 200) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= maximum


def _stable_bytes(path: Path, maximum: int) -> bytes:
    with path.open('rb') as source:
        before = os.fstat(source.fileno())
        if before.st_size > maximum:
            raise ValueError(f'Input exceeds {maximum} bytes')
        # Reading to the global bound preallocates ~16 MiB even for a tiny XML.
        # The descriptor size is already bounded; one extra byte detects growth.
        content = source.read(before.st_size + 1)
        after = os.fstat(source.fileno())
    identity = lambda x: (x.st_dev, x.st_ino, x.st_size, x.st_mtime_ns, x.st_ctime_ns)
    if identity(before) != identity(after) or len(content) != before.st_size:
        raise ValueError('Input changed while being read')
    return content


def _pairs(pairs):
    row = {}
    for key, value in pairs:
        if key in row:
            raise ValueError('Duplicate JSON key')
        row[key] = value
    return row


def _constant(value):
    raise ValueError('Non-finite JSON value')


def _finite_tree(value):
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError('Non-finite JSON value')
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _jsonl(root: Path, relative: str, *, optional=False) -> list[dict[str, Any]]:
    try:
        path = safe_file(root, relative)
    except FileNotFoundError:
        if optional:
            return []
        raise
    rows = []
    with path.open('rb') as source:
        before = os.fstat(source.fileno())
        if before.st_size > MAX_JSONL_BYTES:
            raise ValueError('JSONL file exceeds 64 MiB')
        total = 0
        while line := source.readline(MAX_LINE_BYTES + 1):
            total += len(line)
            if len(line) > MAX_LINE_BYTES or total > MAX_JSONL_BYTES:
                raise ValueError('JSONL byte/line bound exceeded')
            if not line.strip():
                continue
            row = json.loads(line, object_pairs_hook=_pairs, parse_constant=_constant)
            _finite_tree(row)
            if not isinstance(row, dict):
                raise ValueError('JSONL row must be an object')
            rows.append(row)
            if len(rows) > MAX_RECORDS:
                raise ValueError('JSONL record bound exceeded')
        after = os.fstat(source.fileno())
    identity = lambda x: (x.st_dev, x.st_ino, x.st_size, x.st_mtime_ns, x.st_ctime_ns)
    if identity(before) != identity(after) or total != before.st_size:
        raise ValueError('JSONL input changed while being read')
    return rows


class _BoundedTree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > MAX_XML_DEPTH or self.nodes > MAX_XML_NODES:
            raise ValueError('XML depth/node bound exceeded')
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _xml(root: Path):
    raw = _stable_bytes(safe_file(root, XML_PATH), MAX_XML_BYTES)
    # UTF-8 only makes declarations unambiguous, including UTF-16 entity attacks.
    if b'\x00' in raw:
        raise ValueError('Only UTF-8 CVAT XML is supported')
    text = raw.decode('utf-8-sig', errors='strict')
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)', text, re.I):
        raise ValueError('DTD/entity declarations are forbidden')
    declaration = re.match(r'\s*<\?xml[^?]*encoding=[\"\']([^\"\']+)', text, re.I)
    if declaration and declaration[1].lower() not in {'utf-8', 'utf8'}:
        raise ValueError('Only UTF-8 CVAT XML is supported')
    tree = ET.fromstring(raw, parser=ET.XMLParser(target=_BoundedTree()))
    if tree.tag != 'annotations' or tree.findtext('version') != '1.1':
        raise ValueError('Expected native CVAT video XML version 1.1')
    if any(child.tag not in {'version', 'meta', 'track'} for child in tree):
        raise ValueError('Only native video track exports are supported')
    if len(tree.findall('meta')) != 1 or len(tree.findall('version')) != 1:
        raise ValueError('CVAT export must have exactly one version/meta element')
    task_nodes = tree.findall('meta/task')
    project = tree.find('meta/project')
    if project is not None:
        if task_nodes or len(tree.findall('meta/project')) != 1:
            raise ValueError('CVAT metadata must describe one task or one project')
        task_nodes = project.findall('tasks/task')
    elif len(task_nodes) != 1:
        raise ValueError('Expected one native task or a project task collection')
    if not task_nodes or len(task_nodes) > 1000:
        raise ValueError('CVAT export task count must be 1–1000')
    tasks = {}
    for task in task_nodes:
        parsed = _task_metadata(task)
        if parsed['id'] in tasks:
            raise ValueError('Duplicate native task ID')
        tasks[parsed['id']] = parsed
    return tree, tasks, hashlib.sha256(raw).hexdigest(), project is not None


def _task_metadata(task):
    for field in ('id', 'size', 'mode', 'start_frame', 'stop_frame', 'original_size'):
        if len(task.findall(field)) != 1:
            raise ValueError(f'Native task requires exactly one {field} field')
    if len(task.findall('frame_filter')) > 1:
        raise ValueError('Duplicate native frame filter')
    if len(task.findall('flipped')) > 1 or (task.findtext('flipped') or 'False') not in {'False', 'false', '0'}:
        raise ValueError('Flipped source coordinates are unsupported')
    for dimension in ('width', 'height'):
        if len(task.findall(f'original_size/{dimension}')) != 1:
            raise ValueError('Native task dimensions must be unique')
    if task.findtext('mode') != 'interpolation':
        raise ValueError('CVAT task must use interpolation/video mode')
    task_id = task.findtext('id')
    if task_id is None or not re.fullmatch(r'0|[1-9][0-9]{0,11}', task_id):
        raise ValueError('CVAT task ID must be a bounded decimal integer')
    size = _integer(task.findtext('size'), 'task size', minimum=1)
    start = _integer(task.findtext('start_frame'), 'task start_frame')
    stop = _integer(task.findtext('stop_frame'), 'task stop_frame')
    frame_filter = (task.findtext('frame_filter') or '').strip()
    if start != 0 or stop != size - 1 or frame_filter not in {'', 'step=1'}:
        raise ValueError('Segmented or sampled tasks are unsupported; require start 0, step 1, stop=size-1')
    width = _integer(task.findtext('original_size/width'), 'task width', minimum=1)
    height = _integer(task.findtext('original_size/height'), 'task height', minimum=1)
    return {'id': task_id, 'size': size, 'width': width, 'height': height}


def _integer(value: Any, name: str, minimum=0) -> int:
    if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]{0,11}', value):
        raise ValueError(f'{name} must be a bounded decimal integer')
    result = int(value)
    if result < minimum:
        raise ValueError(f'{name} is outside its allowed range')
    return result


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or len(value) > 100:
        raise ValueError('Review timestamp must be timezone-aware')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('Review timestamp must be timezone-aware')
    if parsed > datetime.now(timezone.utc):
        raise ValueError('Review timestamp cannot be in the future')
    return parsed


def _class(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value in STUDY_CLASSES)


def _review(row, metadata):
    if not REVIEW_KEYS.issubset(row) or set(row) - REVIEW_KEYS - REVIEW_OPTIONAL:
        raise ValueError('Adjudication fields do not match the review contract')
    if type(row['schema_version']) is not int or row['schema_version'] != 1:
        raise ValueError('Review schema_version must be 1')
    if any(row[key] != metadata[key] for key in ('dataset_version', 'taxonomy_version')):
        raise ValueError('Review dataset/taxonomy version mismatch')
    if any(not _slug(row[key]) for key in ('review_record_id', 'cvat_task_id', 'cvat_track_id')):
        raise ValueError('Review IDs must be bounded opaque lowercase slugs')
    if any(not _text(row[key]) for key in ('annotator', 'reviewer')) or not _text(row['reason'], 2000):
        raise ValueError('Review needs bounded annotator, reviewer and reason fields')
    if row['annotator'].strip().casefold() == row['reviewer'].strip().casefold():
        raise ValueError('Independent reviewer must differ from annotator')
    reviewed_at = _timestamp(row['reviewed_at'])
    if any(row[key] is not True for key in ('blind_review', 'boxes_reviewed', 'full_scene_reviewed', 'identity_reviewed')):
        raise ValueError('Blind independent, boxes, full-scene and identity review declarations must be true')
    if any(not _class(row[key]) for key in ('initial_study_class', 'independent_study_class', 'final_study_class')):
        raise ValueError('Review study classes must be LV/MV/HV/MC or null')
    final = row['final_study_class']
    status = row['final_status']
    if not isinstance(status, str) or status not in {'reviewed', 'adjudicated', 'unresolved', 'not_applicable'}:
        raise ValueError('Review final_status must be a terminal review state')
    if (status in {'reviewed', 'adjudicated'}) != (final is not None):
        raise ValueError('Hard labels need reviewed/adjudicated state; unresolved/not-applicable must be null')
    disagreement = row['initial_study_class'] != row['independent_study_class']
    changed = final != row['initial_study_class'] or final != row['independent_study_class']
    if (disagreement or changed) and final is not None and status != 'adjudicated':
        raise ValueError('Changed or disputed hard labels must be adjudicated')
    if status == 'adjudicated':
        if not _text(row.get('adjudicator')):
            raise ValueError('Adjudicated labels require an adjudicator')
        if _timestamp(row.get('adjudicated_at')) < reviewed_at:
            raise ValueError('Adjudication cannot precede independent review')
    elif set(row) & REVIEW_OPTIONAL:
        raise ValueError('Only adjudicated decisions can carry adjudicator fields')
    return disagreement


def _attributes(element):
    attributes = {}
    for attr in element.findall('attribute'):
        name = attr.get('name')
        if set(attr.attrib) != {'name'} or name not in ATTRIBUTES or name in attributes or len(attr):
            raise ValueError('Unknown, duplicate or malformed CVAT attribute')
        value = attr.text or ''
        if not value or len(value) > 1000:
            raise ValueError('CVAT attribute must be a nonempty bounded string')
        attributes[name] = value
    return attributes


def _labels(attrs, metadata, group, ambiguity_reasons, observed):
    if set(attrs) != ATTRIBUTES:
        raise ValueError('CVAT shape must preserve all eight taxonomy/review attributes')
    if attrs['taxonomy_version'] != metadata['taxonomy_version'] or attrs['physical_vehicle_group_id'] != group:
        raise ValueError('CVAT taxonomy/group attribute differs from P1')
    study = None if attrs['study_class'] == 'none' else attrs['study_class']
    status = attrs['human_label_status']
    reason = None if attrs['ambiguity_reason'] == 'none' else attrs['ambiguity_reason']
    if not _class(study) or status not in HUMAN_LABEL_STATUSES:
        raise ValueError('Invalid CVAT study class or human label state')
    if reason is not None and reason not in ambiguity_reasons:
        raise ValueError('CVAT ambiguity_reason is outside the taxonomy')
    if status in {'unresolved', 'not_applicable'} and study is not None:
        raise ValueError('Unresolved/not-applicable examples must retain null study class')
    if status in {'reviewed', 'adjudicated'} and study is None:
        raise ValueError('Reviewed hard labels require a study class')
    if status == 'unresolved' and reason is None:
        raise ValueError('Unresolved examples need a controlled ambiguity reason')
    if observed == 'person' and (study is not None or status != 'not_applicable'):
        raise ValueError('People are not applicable to study vehicle classes')
    if observed == 'bicycle' and not (study is None and status == 'not_applicable'):
        if not (study == 'MC' and reason == 'generic_label_mismatch'):
            raise ValueError('Bicycle study labels need explicit human scooter/generic-label mismatch review')
    if observed not in {'person', 'bicycle'} and status == 'not_applicable':
        raise ValueError('Vehicle instances cannot be marked not_applicable')
    if attrs['visibility'] not in {'clear', 'partial', 'occluded', 'unknown'}:
        raise ValueError('Invalid visibility attribute')
    if attrs['truncation'] not in {'none', 'partial', 'unknown'}:
        raise ValueError('Invalid truncation attribute')
    return study, status, reason


def annotation_template(taxonomy: dict[str, Any]) -> list[dict[str, Any]]:
    """Return importable generic labels with independent study attributes."""
    specs = [
        ('study_class', 'select', True, ['none', 'LV', 'MV', 'HV', 'MC']),
        ('human_label_status', 'select', True, ['draft', 'annotated', 'reviewed', 'adjudicated', 'unresolved', 'not_applicable']),
        ('taxonomy_version', 'select', False, [taxonomy['version']]),
        ('physical_vehicle_group_id', 'text', False, []),
        ('visual_subtype', 'text', True, []),
        ('ambiguity_reason', 'select', True, ['none', *taxonomy['ambiguity_reasons']]),
        ('visibility', 'select', True, ['clear', 'partial', 'occluded', 'unknown']),
        ('truncation', 'select', True, ['none', 'partial', 'unknown']),
    ]
    return [{'name': label, 'type': 'rectangle', 'attributes': [
        {'name': name, 'input_type': kind, 'mutable': mutable, 'values': values,
         'default_value': ('unknown' if name in {'visibility', 'truncation'} else
                           values[0] if values else 'none')}
        for name, kind, mutable, values in specs]}
        for label in sorted(GENERIC_LABELS)]


def inspect_annotations(root: Path, *, require_reviewed: bool = False) -> dict[str, Any]:
    """Validate native XML, source rights, split references and human decisions.

    Rows are deterministic metadata recipes for explicitly annotated visible
    keyframes. Interpolated/non-keyframe boxes are checked but never expanded.
    """
    if not isinstance(require_reviewed, bool):
        raise TypeError('require_reviewed must be boolean')
    root = Path(root)
    report = {'schema_version': 1, 'valid': False, 'ready_for_training': False,
              'operation': 'inspect_annotations', 'errors': [], 'warnings': [],
              'rows': [], 'counts': {}, 'artifact_hashes': {}, 'qa': {},
              'geometry_scope': 'declared_source_dimensions_only',
              'review_scope': 'human_declarations_not_authenticated',
              'timestamp_scope': 'nominal_frame_index_divided_by_declared_fps_not_pts',
              'frame_sampling': 'visible_native_keyframes_only_no_interpolation'}
    def error(code, message):
        if len(report['errors']) < 200:
            report['errors'].append({'code': code, 'message': message})
    try:
        core_inputs = ['dataset_manifest.json', 'taxonomy.json', 'manifest.jsonl',
                       'permissions.jsonl', 'split_manifest.jsonl', XML_PATH, BINDINGS_PATH]
        if (root / REVIEW_PATH).exists() or (root / REVIEW_PATH).is_symlink():
            core_inputs.append(REVIEW_PATH)
        initial_hashes = {relative: file_sha256(safe_file(root, relative)) for relative in core_inputs}
        source = validate_dataset(root)
        if not source['valid']:
            report['errors'].extend(source['errors'][:200])
            return report
        metadata = strict_json_object(safe_file(root, 'dataset_manifest.json'))
        taxonomy = strict_json_object(safe_file(root, 'taxonomy.json'))
        report.update({key: metadata[key] for key in ('dataset_version', 'taxonomy_version')})
        assets = _jsonl(root, 'manifest.jsonl')
        permissions = {row['source_permission_id']: row for row in _jsonl(root, 'permissions.jsonl')}
        by_asset = {row['media_asset_id']: row for row in assets}
        splits = _jsonl(root, 'split_manifest.jsonl')
        bindings = _jsonl(root, BINDINGS_PATH)
        tree, tasks, xml_hash, project_export = _xml(root)
        by_native, by_opaque = {}, {}
        for binding in bindings:
            if set(binding) != {'cvat_task_id', 'cvat_xml_task_id', 'media_asset_id'}:
                raise ValueError('Task binding fields do not match the contract')
            if not _slug(binding['cvat_task_id']) or not isinstance(binding['cvat_xml_task_id'], str) or binding['cvat_xml_task_id'] not in tasks:
                raise ValueError('Task binding ID differs from native task metadata')
            if binding['cvat_xml_task_id'] in by_native or binding['cvat_task_id'] in by_opaque:
                raise ValueError('Duplicate native or opaque task binding')
            if not isinstance(binding['media_asset_id'], str) or binding['media_asset_id'] not in by_asset:
                raise ValueError('Task binding references an unknown source asset')
            asset = by_asset[binding['media_asset_id']]
            task = tasks[binding['cvat_xml_task_id']]
            if (task['width'], task['height']) != (asset['width'], asset['height']):
                raise ValueError('CVAT task dimensions differ from source manifest')
            permission = permissions[asset['source_permission_id']]
            if 'annotation' not in permission['permitted_purposes'] or 'annotation' not in asset['permitted_purposes']:
                raise ValueError('Source media and permission ledger both require annotation purpose')
            by_native[binding['cvat_xml_task_id']] = binding
            by_opaque[binding['cvat_task_id']] = binding
        if set(by_native) != set(tasks):
            raise ValueError('Every native task needs exactly one source binding')
        track_map = {}
        for split in splits:
            if split['cvat_task_id'] not in by_opaque:
                raise ValueError('Split manifest contains an unbound task')
            binding = by_opaque[split['cvat_task_id']]
            asset = by_asset[binding['media_asset_id']]
            if split['clip_id'] != asset['clip_id']:
                raise ValueError('Task binding and split source clip disagree')
            for track_id in split['cvat_track_ids']:
                key = (binding['cvat_task_id'], track_id)
                if key in track_map:
                    raise ValueError('Duplicate track mapping in split manifest')
                track_map[key] = split
        reviews = _jsonl(root, REVIEW_PATH, optional=not require_reviewed)
        review_map, review_ids = {}, set()
        class_review_groups = defaultdict(set); class_disagreement_groups = defaultdict(set)
        boundary_groups = defaultdict(set)
        for row in reviews:
            disagreement = _review(row, metadata)
            key = (row['cvat_task_id'], row['cvat_track_id'])
            if key in review_map or row['review_record_id'] in review_ids:
                raise ValueError('Duplicate review record or task/track decision')
            review_map[key] = row; review_ids.add(row['review_record_id'])
            if key not in track_map:
                raise ValueError('Review record references a missing/unbound native track')
            group = track_map[key]['physical_vehicle_group_id']
            class_review_groups[str(row['initial_study_class'])].add(group)
            if disagreement:
                class_disagreement_groups[str(row['initial_study_class'])].add(group)
                pair = '/'.join(sorted((str(row['initial_study_class']), str(row['independent_study_class']))))
                boundary_groups[pair].add(group)
        ambiguity = set(taxonomy['ambiguity_reasons'])
        counts = Counter(); groups = set(); seen_tracks = set(); used_reviews = set()
        decisions_by_group = defaultdict(set)
        class_groups = defaultdict(set)
        for track in tree.findall('track'):
            if set(track.attrib) - {'id', 'label', 'source', 'task_id', 'subset'}:
                raise ValueError('Unsupported track attributes')
            native_task_id = track.get('task_id') if project_export else next(iter(tasks))
            if native_task_id not in by_native:
                raise ValueError('Project track needs a known native task_id')
            if not project_export and track.get('task_id', native_task_id) != native_task_id:
                raise ValueError('Track task_id differs from native task metadata')
            binding = by_native[native_task_id]
            task = tasks[native_task_id]
            asset = by_asset[binding['media_asset_id']]
            if any(child.tag not in {'attribute', 'box'} for child in track):
                raise ValueError('Only axis-aligned box tracks are supported')
            native_id = _integer(track.get('id'), 'track ID')
            track_id = f'track-{native_id}'
            track_key = (binding['cvat_task_id'], track_id)
            if track_key in seen_tracks:
                raise ValueError('Duplicate CVAT track ID')
            seen_tracks.add(track_key)
            if track_key not in track_map:
                raise ValueError('CVAT track missing from P1 split manifest')
            split = track_map[track_key]
            group = split['physical_vehicle_group_id']; groups.add(group)
            observed = track.get('label')
            if observed not in GENERIC_LABELS:
                raise ValueError('CVAT track label must remain one of six generic labels')
            review_key = (binding['cvat_task_id'], track_id)
            review = review_map.get(review_key)
            if require_reviewed and review is None:
                raise ValueError('Every track needs an independent human review record')
            if review is not None:
                used_reviews.add(review_key)
            inherited = _attributes(track)
            previous_frame = -1; visible_keyframes = 0
            track_decisions = set()
            boxes = track.findall('box')
            if not boxes:
                raise ValueError('Every track must have boxes')
            for box in boxes:
                counts['boxes'] += 1
                if counts['boxes'] > MAX_RECORDS:
                    raise ValueError('CVAT box record bound exceeded')
                allowed = {'frame', 'outside', 'occluded', 'keyframe', 'xtl', 'ytl', 'xbr', 'ybr', 'z_order', 'rotation'}
                if set(box.attrib) - allowed or any(child.tag != 'attribute' for child in box):
                    raise ValueError('Unknown box fields/shapes cannot be silently discarded')
                frame = _integer(box.get('frame'), 'box frame')
                if frame <= previous_frame or frame >= task['size']:
                    raise ValueError('Box frames must be unique, ascending and within native task size')
                previous_frame = frame
                if any(box.get(name) not in {'0', '1'} for name in ('outside', 'occluded', 'keyframe')):
                    raise ValueError('Box outside/occluded/keyframe flags must be 0 or 1')
                if 'z_order' in box.attrib:
                    _integer(box.get('z_order'), 'box z_order')
                rotation = float(box.get('rotation', '0'))
                if not math.isfinite(rotation) or rotation != 0:
                    raise ValueError('Rotated boxes are unsupported')
                bbox = [float(box.get(name, 'nan')) for name in ('xtl', 'ytl', 'xbr', 'ybr')]
                if any(not math.isfinite(value) for value in bbox):
                    raise ValueError('Box coordinates must be finite')
                x1, y1, x2, y2 = bbox
                if not (0 <= x1 < x2 <= asset['width'] and 0 <= y1 < y2 <= asset['height']):
                    raise ValueError('Box must be ordered and inside declared source dimensions')
                attrs = {**inherited, **_attributes(box)}
                study, status, reason = _labels(attrs, metadata, group, ambiguity, observed)
                if review is not None and (study != review['final_study_class'] or status != review['final_status']):
                    raise ValueError('CVAT class/state differs from final human review decision')
                if require_reviewed and status not in {'reviewed', 'adjudicated', 'unresolved', 'not_applicable'}:
                    raise ValueError('Reviewed export cannot carry draft or annotated states')
                track_decisions.add((study, status))
                if box.get('outside') == '1':
                    counts['outside_boxes'] += 1
                    continue
                if box.get('keyframe') != '1':
                    counts['non_keyframe_boxes'] += 1
                    continue
                visible_keyframes += 1
                counts['visible_keyframes'] += 1
                counts[f'status_{status}'] += 1
                if study is not None and status in {'reviewed', 'adjudicated'}:
                    counts['hard_class_candidates'] += 1
                    class_groups[study].add(group)
                timestamp_ms = frame * 1000 / asset['fps']
                if not math.isfinite(timestamp_ms):
                    raise ValueError('Derived timestamp is non-finite')
                row = {'dataset_version': metadata['dataset_version'],
                    'taxonomy_version': metadata['taxonomy_version'],
                    'media_asset_id': asset['media_asset_id'], 'media_sha256': asset['sha256'],
                    'source_permission_id': asset['source_permission_id'], 'site_id': asset['site_id'],
                    'capture_session_id': asset['capture_session_id'], 'clip_id': asset['clip_id'],
                    'physical_vehicle_group_id': group, 'cvat_task_id': binding['cvat_task_id'],
                    'cvat_track_id': track_id, 'frame_id': frame,
                    'timestamp_ms': round(timestamp_ms, 6),
                    'bbox_xyxy_pixels': bbox, 'observed_label': observed,
                    'study_class': study, 'human_label_status': status,
                    'visual_subtype': None if attrs['visual_subtype'] == 'none' else attrs['visual_subtype'],
                    'visibility': attrs['visibility'], 'truncation': attrs['truncation'],
                    'ambiguity_reason': reason, 'split': split['split'],
                    'review_record_id': review['review_record_id'] if review else None}
                report['rows'].append(row)
            if not visible_keyframes:
                raise ValueError('Every track must retain at least one visible native keyframe')
            if len(track_decisions) != 1:
                raise ValueError('Mixed class/state tracks must be split into reviewed fragments with the same P1 group')
            decision = next(iter(track_decisions))
            if decision[0] is not None:
                decisions_by_group[group].add(decision[0])
            counts['tracks'] += 1
        if not seen_tracks:
            raise ValueError('CVAT export has no track annotations')
        if set(track_map) != seen_tracks:
            raise ValueError('P1 mapped tracks are missing from the native export')
        if set(review_map) != used_reviews:
            raise ValueError('Review records reference missing/unbound native tracks')
        if any(len(values) > 1 for values in decisions_by_group.values()):
            raise ValueError('The same physical vehicle group carries contradictory hard classes')
        report['rows'].sort(key=lambda row: (row['cvat_task_id'], row['cvat_track_id'], row['frame_id']))
        counts['source_clips'] = len({item['media_asset_id'] for item in bindings})
        counts['native_tasks'] = len(tasks); counts['vehicle_groups'] = len(groups)
        counts['review_records'] = len(reviews)
        report['counts'] = dict(sorted(counts.items()))
        ratios = {key: {'independently_reviewed_groups': len(values),
                        'disagreements': len(class_disagreement_groups[key]),
                        'disagreement_rate': len(class_disagreement_groups[key]) / len(values)}
                  for key, values in sorted(class_review_groups.items())}
        pause = any(value['disagreement_rate'] > 0.1 for value in ratios.values())
        report['qa'] = {'class_review': ratios, 'pause_and_recalibrate_recommended': pause, 'pause_required': pause,
            'boundary_pair_disagreement_groups': {key: len(values) for key, values in sorted(boundary_groups.items())},
            'reviewed_distinct_groups_by_class': {key: len(class_groups[key]) for key in sorted(STUDY_CLASSES)},
            'full_scene_coverage_is_human_declared': True,
            'every_visible_object_found_is_not_machine_verifiable': True,
            'all_tracks_reviewed': len(used_reviews) == len(seen_tracks)}
        if pause:
            report['warnings'].append({'code': 'PILOT_DISAGREEMENT_TRIGGER',
                'message': 'More than 10% initial disagreement in a class; pause affected labeling, revise guide and recalibrate. This is a workflow trigger, not model accuracy.'})
        relatives = ['dataset_manifest.json', 'taxonomy.json', 'manifest.jsonl', 'permissions.jsonl',
                     'split_manifest.jsonl', XML_PATH, BINDINGS_PATH]
        if reviews or require_reviewed:
            relatives.append(REVIEW_PATH)
        report['artifact_hashes'] = {**source['hashes'], **{relative: file_sha256(safe_file(root, relative)) for relative in relatives}}
        if any(report['artifact_hashes'].get(path) != value for path, value in initial_hashes.items()):
            raise ValueError('Annotation inputs changed during inspection')
        if report['artifact_hashes'][XML_PATH] != xml_hash:
            raise ValueError('Native export changed during inspection')
        report['valid'] = True
    except (OSError, ValueError, TypeError, KeyError, ET.ParseError, RecursionError, OverflowError) as exc:
        error('ANNOTATION_INVALID', str(exc))
        report['rows'] = []
    return report


def build_track_crop_rows(root: Path, *, require_reviewed: bool = True) -> dict[str, Any]:
    """Return a validated metadata-only index; this function never writes it."""
    report = inspect_annotations(root, require_reviewed=require_reviewed)
    report['operation'] = 'build_track_crop_rows'
    return report


def validate_track_crop_index(root: Path) -> dict[str, Any]:
    """Reject lost/altered attributes by comparing against canonical conversion."""
    report = inspect_annotations(root, require_reviewed=True)
    report['operation'] = 'validate_track_crop_index'
    if not report['valid']:
        return report
    try:
        actual = _jsonl(Path(root), CROP_PATH)
        # Ordering is part of the deterministic output contract.
        if actual != report['rows']:
            raise ValueError('Crop index differs from native keyframes/review/provenance or deterministic ordering')
        report['artifact_hashes'][CROP_PATH] = file_sha256(safe_file(Path(root), CROP_PATH))
    except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        report['valid'] = False
        report['errors'].append({'code': 'CROP_INDEX_INVALID', 'message': str(exc)})
    return report


def build_blind_review_export(root: Path) -> dict[str, Any]:
    """Prepare a native XML copy with prior study judgments withheld.

    Generic labels and geometry are retained as review context. Group IDs must
    already be opaque: arbitrary human meaning encoded in an ID cannot be
    automatically removed while preserving that identity. This is a review
    aid, not proof that an independent review took place. Import fidelity still
    requires the documented local CVAT pilot before real annotation begins.
    """
    inspected = inspect_annotations(root, require_reviewed=False)
    # Deliberately do not include original crop rows or per-class QA decisions
    # in this result: a review-pack publisher must not disclose them alongside
    # the XML that withholds them.
    result = {'schema_version': 1, 'operation': 'build_blind_review_export',
              'valid': inspected['valid'], 'ready_for_training': False,
              'errors': inspected['errors'], 'warnings': [],
              'artifact_hashes': inspected['artifact_hashes'],
              'xml': None, 'counts': {},
              'review_scope': 'prior_study_labels_withheld_generic_geometry_retained',
              'review_performed': False}
    if not inspected['valid']:
        return result
    try:
        original, tasks, digest, project_export = _xml(Path(root))
        if digest != inspected['artifact_hashes'][XML_PATH]:
            raise ValueError('Native export changed during blind-copy preparation')
        taxonomy = strict_json_object(safe_file(Path(root), 'taxonomy.json'))
        output = ET.Element('annotations')
        ET.SubElement(output, 'version').text = '1.1'
        meta = ET.SubElement(output, 'meta')
        if project_export:
            holder = ET.SubElement(meta, 'project')
            project_id = original.findtext('meta/project/id')
            if project_id is not None:
                ET.SubElement(holder, 'id').text = project_id
            task_holder = ET.SubElement(holder, 'tasks')
            original_tasks = original.findall('meta/project/tasks/task')
        else:
            holder = meta
            task_holder = meta
            original_tasks = original.findall('meta/task')
        for old_task in original_tasks:
            new_task = ET.SubElement(task_holder, 'task')
            for field in ('id', 'size', 'mode', 'overlap', 'start_frame', 'stop_frame',
                          'frame_filter', 'original_size'):
                node = old_task.find(field)
                if node is not None:
                    new_task.append(ET.fromstring(ET.tostring(node, encoding='utf-8')))
        labels_parent = holder if project_export else meta.find('task')
        labels = ET.SubElement(labels_parent, 'labels')
        for label in annotation_template(taxonomy):
            node = ET.SubElement(labels, 'label')
            ET.SubElement(node, 'name').text = label['name']
            ET.SubElement(node, 'type').text = 'rectangle'
            attributes = ET.SubElement(node, 'attributes')
            for attribute in label['attributes']:
                attr_node = ET.SubElement(attributes, 'attribute')
                for field in ('name', 'input_type', 'default_value'):
                    ET.SubElement(attr_node, field).text = attribute[field]
                ET.SubElement(attr_node, 'mutable').text = str(attribute['mutable'])
                ET.SubElement(attr_node, 'values').text = '\n'.join(attribute['values'])
        resets = {'study_class': 'none', 'human_label_status': 'draft',
                  'visual_subtype': 'none', 'ambiguity_reason': 'none'}
        track_count = box_count = 0
        for old_track in original.findall('track'):
            track = ET.fromstring(ET.tostring(old_track, encoding='utf-8'))
            track.attrib.pop('source', None)
            for attr in track.findall('.//attribute'):
                if attr.get('name') in resets:
                    attr.text = resets[attr.get('name')]
            output.append(track)
            track_count += 1
            box_count += len(track.findall('box'))
        ET.indent(output, space='  ')
        result['xml'] = '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(output, encoding='unicode') + '\n'
        result['counts'] = {'native_tasks': len(tasks), 'tracks': track_count, 'boxes': box_count}
        result.update({key: inspected[key] for key in ('dataset_version', 'taxonomy_version')})
    except (OSError, ValueError, TypeError, ET.ParseError, RecursionError) as exc:
        result['valid'] = False
        result['xml'] = None
        result['errors'].append({'code': 'BLIND_REVIEW_INVALID', 'message': str(exc)})
    return result
