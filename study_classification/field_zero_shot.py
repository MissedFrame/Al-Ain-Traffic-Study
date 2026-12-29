"""Name the vehicle type of every counted crossing of a finished field run with the zero-shot classifier.

The field run stays the authority for what crossed the line and for its own class. Every event is copied
whole and gets one added block; no event, count or class of the field run is changed.
"""
from collections import Counter, defaultdict
import gzip
import hashlib
import json
from pathlib import Path
from time import perf_counter

from . import CLASS_ORDER, recording_zero_shot, zero_shot_policy
from .field_vehicle_views import digest

POLICY_ID = 'field_zero_shot_v1'
SCHEMA_VERSION = 1
FIELD_UNKNOWN, FIELD_THREE_WHEELER = 'UNKNOWN', '3W'
FIELD_CLASSES = ('LV', 'MV', 'HV', 'MC', FIELD_THREE_WHEELER, FIELD_UNKNOWN)
TRACE_OBSERVATIONS, SUPPORT_OBSERVATIONS = 'first_pass_trace', 'recovery_support'
ADDED_ACTION = 'added'
SCORED, NOT_CLASSIFIED = 'scored', 'not_classified'
NO_BOXES_REASON = 'no_track_and_no_support_boxes'
SAME, DIFFERENT = 'same', 'different'
THEIRS_UNKNOWN, OURS_UNKNOWN, BOTH_UNKNOWN = 'theirs_unknown', 'ours_unknown', 'both_unknown'
THEIRS_THREE_WHEELER = 'theirs_three_wheeler'
AGREEMENTS = (SAME, DIFFERENT, THEIRS_UNKNOWN, OURS_UNKNOWN, BOTH_UNKNOWN, THEIRS_THREE_WHEELER, NOT_CLASSIFIED)
NO_CAPTURE_CLASS = 'no_capture_class'
CROP_DIGEST = 'sha256_of_the_rgb24_pixels_of_the_crop_row_by_row'
SCORE_DECIMALS = 4


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def load_run(video, folder):
    """Read a finished field run, refusing one that was not made from this video, this trace and this first pass."""
    primary_file, final_file, trace_file = (Path(folder) / name for name in ('primary.json', 'final.json', 'frames.gz'))
    primary = json.loads(primary_file.read_bytes())
    final = json.loads(final_file.read_bytes())
    source = primary['source_info']['sha256']
    _require(final['source'] == source and digest(video) == source,
             'Video is not the one the field run was made from')
    _require(final['session'] == primary['session_id'], 'Field review and first pass are from different sessions')
    _require(final['trace'] == primary['counter_replay']['observations_sha256'] and digest(trace_file) == final['trace'],
             'Frame trace is not the one the field run was made from')
    _require(final['automatic']['input_sha256'] == digest(primary_file),
             'Field review was made from a different first pass')
    _require(final['frames'] == primary['frames'] == primary['session_frames'],
             'Field run does not cover one complete recording')
    _require(all(event['trial'] in FIELD_CLASSES for event in final['events'])
             and Counter(event['trial'] for event in final['events']) == Counter(final['counts']),
             'Field review counts differ from its crossings')
    return primary, final


def read_trace(trace_file, primary):
    """Return the clock of every frame and, per first-pass track, its confirmed (frame, elapsed, box) observations."""
    tracks = {track['track_id'] for track in primary['tracks_detail']}
    clocks, paths = [], defaultdict(list)
    with gzip.open(trace_file, 'rt', encoding='utf8') as stream:
        for frame, line in enumerate(stream, 1):
            elapsed, rows = json.loads(line)
            _require(type(elapsed) is int and (not clocks or elapsed > clocks[-1]), 'Frame trace clock does not advance')
            clocks.append(elapsed)
            seen = set()
            for key, confirmed, left, top, right, bottom in rows:
                _require(type(key) is int and key not in seen and confirmed in (0, 1)
                         and 0 <= left < right <= 1 and 0 <= top < bottom <= 1, 'Frame trace holds an invalid observation')
                seen.add(key)
                if confirmed:
                    _require(key in tracks, 'Frame trace confirms a track the first pass does not list')
                    paths[key].append((frame, elapsed, (left, top, right, bottom)))
    _require(len(clocks) == primary['frames'], 'Frame trace does not hold every frame of the recording')
    return clocks, dict(paths)


def joined_paths(paths, links):
    """Add a linked track's observations to the earlier track it continues, the way the field review joins them."""
    joined = {key: list(path) for key, path in paths.items()}
    members = {key: [key] for key in paths}
    for link in links:
        earlier, later = link['left'], link['right']
        _require(earlier in joined and later in joined, 'Field review links a track the frame trace does not hold')
        joined[earlier] = joined[earlier] + joined[later]
        members[earlier] = members[earlier] + members[later]
    return joined, members


def support_observations(final, clocks, first_pass_tracks):
    """Per crossing the field review added from its own detections: the boxes it kept as support, timed by the trace."""
    added = {}
    for record in (*final.get('evidence', ()), *final.get('line_evidence', ())):
        if record['action'] != ADDED_ACTION:
            continue
        key = record['track_id']
        _require(key not in added and key not in first_pass_tracks, 'Added crossing reuses a track number')
        observations = []
        for frame, _, _, *box in sorted(record.get('support', ()), key=lambda row: row[0]):
            _require(type(frame) is int and 1 <= frame <= len(clocks) and len(box) == 4,
                     'Support box lies outside the recording')
            left, top, right, bottom = (min(1.0, max(0.0, edge)) for edge in box)
            if left < right and top < bottom:
                observations.append((frame, clocks[frame - 1], (left, top, right, bottom)))
        added[key] = observations
    return added


def crossing_observations(event, joined, members, added):
    """Where a crossing's pictures come from, the first-pass tracks behind it, and its observations in time order."""
    key = event['track_id']
    if key in joined:
        return TRACE_OBSERVATIONS, members[key], joined[key]
    if added.get(key):
        return SUPPORT_OBSERVATIONS, [], added[key]
    return None, [], []


def chosen_crops(observations, *, width, height):
    """The views the recording classifier chooses from these observations, with the crop and box size it scores."""
    crops = []
    for frame, elapsed, (left, top, right, bottom) in zero_shot_policy.choose_views(observations, width=width, height=height):
        pixel_box = (left * width, top * height, right * width, bottom * height)
        crops.append({'frame': frame, 'elapsed_us': elapsed, 'box': [left, top, right, bottom],
                      'crop_bounds': zero_shot_policy.crop_bounds(pixel_box, width, height),
                      'box_size': (pixel_box[2] - pixel_box[0], pixel_box[3] - pixel_box[1])})
    return crops


def decoded_frames(video, wanted, frames, dimensions):
    """Yield (frame number, picture) for the wanted frames, counting decoded frames from one as the frame trace does."""
    import av

    count = 0
    with av.open(str(video), options={'protocol_whitelist': 'file', 'enable_drefs': '0'}) as container:
        stream = container.streams.video[0]
        stream.thread_type = 'AUTO'
        for count, frame in enumerate(container.decode(stream), 1):
            _require([frame.width, frame.height] == list(dimensions), 'Video frame size differs from the field run')
            if count in wanted:
                with frame.to_image() as image:
                    yield count, image
    _require(count == frames, 'Video does not hold the frames of the field run')


def three_wheeler_capture_class():
    """The capture class the policy names three-wheelers with, None while it has none."""
    return getattr(zero_shot_policy, 'THREE_WHEELER_CLASS', None)


def names_three_wheelers():
    return three_wheeler_capture_class() is not None or FIELD_THREE_WHEELER in zero_shot_policy.class_map().values()


def field_equivalent_class(decision):
    """The field review's code for a zero-shot decision.

    That is its study class, except that a three-wheeler, which the four study classes leave undecided, is
    the field review's three-wheeler code, so that the two answers can be compared.
    """
    if (decision['study_class'] == zero_shot_policy.UNDECIDED and decision['capture_class'] is not None
            and decision['capture_class'] == three_wheeler_capture_class()):
        return FIELD_THREE_WHEELER
    return decision['study_class']


def agreement(field_class, equivalent_class):
    """Compare the field class of a crossing with the zero-shot answer in field codes, None when nothing was scored."""
    if equivalent_class is None:
        return NOT_CLASSIFIED
    if field_class == FIELD_THREE_WHEELER and not names_three_wheelers():
        return THEIRS_THREE_WHEELER
    ours_unknown = equivalent_class == zero_shot_policy.UNDECIDED
    if field_class == FIELD_UNKNOWN:
        return BOTH_UNKNOWN if ours_unknown else THEIRS_UNKNOWN
    if ours_unknown:
        return OURS_UNKNOWN
    return SAME if field_class == equivalent_class else DIFFERENT


def totals(rows):
    """Count the crossings by capture class, by field class against the zero-shot answer, and by agreement."""
    named_classes = tuple(dict.fromkeys((*CLASS_ORDER, *((FIELD_THREE_WHEELER,) if names_three_wheelers() else ()))))
    capture_columns = (*zero_shot_policy.class_map(), NO_CAPTURE_CLASS)
    by_capture_class = dict.fromkeys(capture_columns, 0)
    by_class = {field_class: dict.fromkeys((*named_classes, zero_shot_policy.UNDECIDED, NOT_CLASSIFIED), 0)
                for field_class in FIELD_CLASSES}
    by_field_and_capture_class = {field_class: dict.fromkeys(capture_columns, 0) for field_class in FIELD_CLASSES}
    agreements = dict.fromkeys(AGREEMENTS, 0)
    unknown = named = 0
    for row in rows:
        ours = row['zero_shot']
        column = ours['field_equivalent_class'] or NOT_CLASSIFIED
        capture_column = ours['capture_class'] or NO_CAPTURE_CLASS
        by_capture_class[capture_column] += 1
        by_class[row['trial']][column] += 1
        by_field_and_capture_class[row['trial']][capture_column] += 1
        agreements[ours['agreement']] += 1
        if row['trial'] == FIELD_UNKNOWN:
            unknown += 1
            named += column in named_classes
    return {'crossings': len(rows), 'by_capture_class': by_capture_class,
            'field_class_by_zero_shot_class': by_class, 'field_class_by_capture_class': by_field_and_capture_class,
            'agreement': agreements, 'field_unknown_crossings': unknown, 'field_unknown_crossings_named': named}


def _crossing_block(event, plan, views, decide):
    if plan['observations_from'] is None:
        return {'status': NOT_CLASSIFIED, 'study_class': None, 'capture_class': None, 'reason': NO_BOXES_REASON,
                'field_equivalent_class': None, 'agreement': agreement(event['trial'], None),
                'observations_from': None, 'source_track_ids': [], 'views': []}
    decision = decide(views)
    equivalent_class = field_equivalent_class(decision)
    return {'status': SCORED, **decision, 'field_equivalent_class': equivalent_class,
            'agreement': agreement(event['trial'], equivalent_class),
            'observations_from': plan['observations_from'], 'source_track_ids': plan['source_track_ids'],
            'views': [{'frame': crop['frame'], 'elapsed_us': crop['elapsed_us'], 'box': crop['box'],
                       'crop_bounds': list(crop['crop_bounds']), 'crop_sha256': crop['crop_sha256'],
                       'class_scores': {code: round(score, SCORE_DECIMALS) for code, score in view.class_scores.items()}}
                      for crop, view in zip(plan['crops'], views, strict=True)]}


def classify_crossings(video, folder, repo_root, *, device='cuda', scorer_factory=None, crops_directory=None,
                       policy_id=zero_shot_policy.POLICY_ID):
    """Return every counted crossing of a field run with the zero-shot class of its vehicle beside the field class.

    A crossing is read from the confirmed observations of its track, joined to the track the field review
    linked it with, or from the support boxes of a crossing that review added without a track. Crossings of
    the same track share one decision, as the recording classifier decides once per track. The policy names
    the rule of the recording classifier that decides them.
    """
    _require(device in ('cuda', 'cpu'), 'Unsupported zero-shot device')
    _require(policy_id in zero_shot_policy.RULES, 'Unknown zero-shot decision rule')
    rule = zero_shot_policy.RULES[policy_id]
    video, folder = Path(video), Path(folder)
    primary, final = load_run(video, folder)
    width, height = primary['source_info']['dimensions']
    clocks, paths = read_trace(folder / 'frames.gz', primary)
    joined, members = joined_paths(paths, final['links'])
    added = support_observations(final, clocks, {track['track_id'] for track in primary['tracks_detail']})
    plans, wanted = {}, defaultdict(list)
    for event in final['events']:
        key = event['track_id']
        if key in plans:
            continue
        source, source_track_ids, observations = crossing_observations(event, joined, members, added)
        plans[key] = {'observations_from': source, 'source_track_ids': source_track_ids,
                      'crops': chosen_crops(observations, width=width, height=height)}
        for crop in plans[key]['crops']:
            wanted[crop['frame']].append((key, crop))
    chosen_views = sum(len(plan['crops']) for plan in plans.values())
    if crops_directory is not None:
        Path(crops_directory).mkdir(parents=True, exist_ok=False)

    views, model_load_ms, scoring_ms = {}, 0, 0
    if wanted:
        started = perf_counter()
        votes = recording_zero_shot.CropVotes(recording_zero_shot._scorer(Path(repo_root), device, scorer_factory, rule.head()))
        model_load_ms = round((perf_counter() - started) * 1000)
        started = perf_counter()
        for frame, image in decoded_frames(video, wanted, primary['frames'], primary['source_info']['dimensions']):
            for key, crop in wanted[frame]:
                with image.crop(crop['crop_bounds']) as picture:
                    crop['crop_sha256'] = hashlib.sha256(picture.tobytes()).hexdigest()
                    if crops_directory is not None:
                        picture.save(Path(crops_directory) / f'track-{key}-frame-{frame}.png')
                votes.visit((key, crop['crop_bounds'], crop['box_size']), image)
        votes.flush()
        _require(votes.scored == chosen_views, 'Not every chosen view was decoded and scored')
        views, scoring_ms = votes.views, round((perf_counter() - started) * 1000)

    rows = [{**event, 'zero_shot': _crossing_block(event, plans[event['track_id']], views.get(event['track_id'], ()), rule.decide)}
            for event in final['events']]
    automatic = final['automatic']
    return {'schema_version': SCHEMA_VERSION, 'policy_id': POLICY_ID,
            'source': final['source'], 'session': final['session'], 'trace': final['trace'], 'frames': final['frames'],
            'field': {'policy': automatic['policy'], 'mode': automatic['mode'], 'review_policy': final['policy'],
                      'primary_sha256': automatic['input_sha256'], 'final_sha256': digest(folder / 'final.json'),
                      'counts': final['counts'], 'crossings': len(final['events']),
                      'rejected_crossings': len(final['rejected']), 'links': len(final['links'])},
            'model': recording_zero_shot.zero_shot_model(device), 'policy': rule.policy(),
            'crop_digest': CROP_DIGEST, 'events': rows, 'totals': totals(rows),
            'processing': {'scored_tracks': sum(plan['observations_from'] is not None for plan in plans.values()),
                           'scored_views': chosen_views, 'model_load_ms': model_load_ms, 'scoring_ms': scoring_ms}}


def publish(output, document):
    """Write the result once; an existing file is never replaced."""
    output = Path(output)
    text = json.dumps(document, separators=(',', ':'), allow_nan=False)
    with output.open('x', encoding='utf8') as stream:
        stream.write(text)
    return output
