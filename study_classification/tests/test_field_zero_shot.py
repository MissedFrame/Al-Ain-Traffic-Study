from collections import Counter, defaultdict
from fractions import Fraction
import gzip
import hashlib
import json
from pathlib import Path
from random import Random
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from study_classification import field_zero_shot, recording_zero_shot, zero_shot_policy
from study_classification.zero_shot_scorer import SIGLIP2

WIDTH, HEIGHT = 640, 360
FRAMES, FRAME_US = 12, 100_000
MATCH, NO_MATCH, BACKGROUND_LOGIT = 4.0, -8.0, -6.0
# The stand-in head is sure enough of a pickup to outweigh the stand-in prompt logits.
HEAD_SURE, HEAD_OTHERWISE = -1e-9, -40.0
SESSION = 'recording:synthetic'
LINE = [0.0, 0.5, 1.0, 0.5]
# Every vehicle keeps one column of the picture, painted with its own red level, which the stand-in scorer reads back.
RED_STEP = 20
COLUMN_OF = {1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 6: 5, 7: 6, 8: 6, 9: 7, 20: 8}
SEEN_IN_COLUMN = ['CAR', 'BUS', 'VAN', None, None, 'MOTORCYCLE', 'MINIBUS', 'CAR', 'MOTORCYCLE']
REJECTED_TRACK, SUPPORTED_ADDITION, BARE_ADDITION = 9, 20, 21
FIRST_PASS_FRAMES = {1: range(1, 13), 2: range(1, 13), 3: range(1, 13), 4: range(1, 13), 5: range(1, 13),
                     6: range(1, 13), 7: range(1, 6), 8: range(7, 13), 9: range(1, 13)}
TENTATIVE_FRAMES = {2: (1, 2)}
SUPPORT_FRAMES = range(3, 9)
DECODED_FRAMES = field_zero_shot.decoded_frames


def box_of(track):
    left = 0.04 + COLUMN_OF[track] * 0.085
    return [left, 0.3, left + 0.06, 0.6]


def crossing(track, field_class, elapsed_us, **further):
    return dict(track_id=track, elapsed_us=elapsed_us, direction='negative_to_positive', frame_before=6, frame_after=7,
                trial=field_class, reason='original', source_id=track, crossing_index=1, **further)


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class FieldZeroShotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.video = self.root / 'clip.mp4'
        self.video.write_bytes(b'synthetic video')
        self.folder = self.root / 'run'
        self.folder.mkdir()
        self.trace_rows = [[frame * FRAME_US - FRAME_US,
                            [[track, int(frame not in TENTATIVE_FRAMES.get(track, ())), *box_of(track)]
                             for track, frames in FIRST_PASS_FRAMES.items() if frame in frames]
                            + ([[99, 0, 0.9, 0.8, 0.95, 0.9]] if frame == 4 else [])]
                           for frame in range(1, FRAMES + 1)]
        self.primary = dict(
            session_id=SESSION, frames=FRAMES, session_frames=FRAMES, line=LINE, scene_profile='coverage',
            source_info=dict(name='clip.mp4', sha256=sha256_of(self.video), dimensions=[WIDTH, HEIGHT]),
            tracks_detail=[dict(track_id=track, label='car', first_frame=frames[0], last_frame=frames[-1],
                                study_class='UNKNOWN', reason='unsampled') for track, frames in FIRST_PASS_FRAMES.items()])
        self.events = [
            crossing(1, 'LV', 310_000), crossing(2, 'MV', 320_000), crossing(3, 'UNKNOWN', 330_000),
            crossing(4, 'LV', 340_000), crossing(5, 'UNKNOWN', 350_000), crossing(6, '3W', 360_000),
            dict(crossing(7, 'MV', 610_000), source_id=8),
            dict(crossing(SUPPORTED_ADDITION, 'MC', 620_000), reason='gate_recovery'),
            dict(crossing(BARE_ADDITION, 'UNKNOWN', 630_000), reason='rider_gap'),
            dict(crossing(1, 'LV', 910_000, class_source_id=4), crossing_index=2)]
        for added in self.events[7:9]:
            del added['source_id']
        support = [[frame, 0.8, 'MC', *box_of(SUPPORTED_ADDITION)] for frame in SUPPORT_FRAMES]
        self.final = dict(
            policy='field_line_review_v1', session=SESSION, source=self.primary['source_info']['sha256'], line=LINE,
            frames=FRAMES, links=[dict(left=7, right=8, from_frame=5, to_frame=7, color_error=3.5)],
            rejected=[dict(crossing(REJECTED_TRACK, 'LV', 300_000), reason='overlapping_ids', kept_id=1)],
            evidence=[dict(action='confirmed', track_id=1, support=[[2, 0.9, 'LV', 0.5, 0.5, 0.6, 0.6]]),
                      dict(action='added', track_id=SUPPORTED_ADDITION, label='MC', support=support[::-1])],
            line_evidence=[dict(action='added', track_id=BARE_ADDITION, label='UNKNOWN', method='rider_gap')],
            automatic=dict(policy='automatic_recording_v3', mode='riders'))
        self._write_run()
        self.enterContext(patch.object(field_zero_shot, 'decoded_frames', self._decoded_frames))
        self.enterContext(patch.object(recording_zero_shot, 'import_module', return_value=None))
        self.scorer = Mock(checkpoint=SIGLIP2, device=SimpleNamespace(type='cuda'),
                           prompt_classes=[code for code in zero_shot_policy.class_map() for _ in range(2)],
                           further_labels=[label for label in zero_shot_policy.further_prompts() for _ in range(2)],
                           head_classes=[])
        self.scorer.encode.side_effect = self._encode
        self.factory = Mock(return_value=self.scorer)
        self.scored_columns = []

    def _write_run(self):
        with gzip.open(self.folder / 'frames.gz', 'wt', encoding='utf8') as stream:
            for row in self.trace_rows:
                stream.write(json.dumps(row, separators=(',', ':')) + '\n')
        self.primary['counter_replay'] = dict(observations_sha256=sha256_of(self.folder / 'frames.gz'))
        (self.folder / 'primary.json').write_text(json.dumps(self.primary), encoding='utf8')
        self.final.update(events=self.events, trace=self.primary['counter_replay']['observations_sha256'],
                          counts=dict(Counter(event['trial'] for event in self.events)))
        self.final['automatic']['input_sha256'] = sha256_of(self.folder / 'primary.json')
        (self.folder / 'final.json').write_text(json.dumps(self.final), encoding='utf8')

    def _picture(self):
        image = Image.new('RGB', (WIDTH, HEIGHT))
        for column in range(len(SEEN_IN_COLUMN)):
            left = 0.04 + column * 0.085
            image.paste(((column + 1) * RED_STEP, 0, 0),
                        (round(left * WIDTH) - 2, 0, round((left + 0.06) * WIDTH) + 2, HEIGHT))
        return image

    def _decoded_frames(self, video, wanted, frames, dimensions):
        self.assertEqual((video, frames, list(dimensions)), (self.video, FRAMES, [WIDTH, HEIGHT]))
        for frame in range(1, frames + 1):
            if frame in wanted:
                with self._picture() as image:
                    yield frame, image

    def _encode(self, images):
        rows = []
        for image in images:
            column = round(image.getpixel((image.width // 2, image.height // 2))[0] / RED_STEP) - 1
            self.scored_columns.append(column)
            seen = SEEN_IN_COLUMN[column]
            rows.append([MATCH if code == seen else NO_MATCH for code in self.scorer.prompt_classes]
                        + [BACKGROUND_LOGIT if contest == zero_shot_policy.BACKGROUND else NO_MATCH
                           for contest, _ in self.scorer.further_labels]
                        + [HEAD_SURE if code == 'PICKUP' else HEAD_OTHERWISE for code in self.scorer.head_classes])
        return rows

    def _run(self, **options):
        return field_zero_shot.classify_crossings(self.video, self.folder, self.root, scorer_factory=self.factory, **options)

    def _blocks(self, document):
        return {(row['track_id'], row['crossing_index']): row['zero_shot'] for row in document['events']}

    def test_every_counted_crossing_keeps_its_fields_and_gains_the_zero_shot_class(self):
        document = self._run()
        self.assertEqual([{name: value for name, value in row.items() if name != 'zero_shot'} for row in document['events']],
                         self.events)
        self.assertEqual(document['field']['counts'], self.final['counts'])
        class_map = zero_shot_policy.class_map()
        three_wheeler = 'different' if field_zero_shot.names_three_wheelers() else 'theirs_three_wheeler'
        expected = {(1, 1): ('CAR', 'same'), (1, 2): ('CAR', 'same'), (2, 1): ('BUS', 'different'),
                    (3, 1): ('VAN', 'theirs_unknown'), (6, 1): ('MOTORCYCLE', three_wheeler),
                    (7, 1): ('MINIBUS', 'same'), (SUPPORTED_ADDITION, 1): ('MOTORCYCLE', 'same')}
        blocks = self._blocks(document)
        for key, (capture_class, agreement) in expected.items():
            with self.subTest(crossing=key):
                block = blocks[key]
                self.assertEqual((block['status'], block['capture_class'], block['study_class'], block['reason'],
                                  block['agreement']),
                                 ('scored', capture_class, class_map[capture_class], zero_shot_policy.VOTE_REASON, agreement))
                self.assertEqual(block['field_equivalent_class'], block['study_class'])
        for key, agreement in (((4, 1), 'ours_unknown'), ((5, 1), 'both_unknown')):
            block = blocks[key]
            self.assertEqual((block['status'], block['capture_class'], block['study_class'], block['reason'],
                              block['agreement']),
                             ('scored', None, zero_shot_policy.UNDECIDED, 'background_beats_vehicle', agreement))

    def test_the_result_names_the_model_the_prompts_and_both_policies(self):
        document = self._run()
        self.assertEqual(document['policy_id'], field_zero_shot.POLICY_ID)
        self.assertEqual(document['model'], recording_zero_shot.zero_shot_model('cuda'))
        self.assertEqual(document['policy'], zero_shot_policy.policy())
        self.assertEqual(document['policy']['policy_id'], zero_shot_policy.POLICY_ID)
        self.assertEqual(document['policy']['prompts_sha256'], zero_shot_policy.prompts()['sha256'])
        self.assertEqual((document['source'], document['session'], document['trace'], document['frames']),
                         (self.final['source'], SESSION, self.final['trace'], FRAMES))
        self.assertEqual(document['field'], {
            'policy': 'automatic_recording_v3', 'mode': 'riders', 'review_policy': 'field_line_review_v1',
            'primary_sha256': sha256_of(self.folder / 'primary.json'), 'final_sha256': sha256_of(self.folder / 'final.json'),
            'counts': self.final['counts'], 'crossings': 10, 'rejected_crossings': 1, 'links': 1})
        self.factory.assert_called_once_with(self.root, 'cuda', None)

    def test_the_trained_head_rule_names_every_accepted_vehicle_and_is_recorded(self):
        head = zero_shot_policy.head()
        self.scorer.head_classes = list(head['classes'])
        document = self._run(policy_id=zero_shot_policy.HEAD_POLICY_ID)
        self.assertEqual(document['policy'], zero_shot_policy.head_policy())
        self.factory.assert_called_once_with(self.root, 'cuda', head)
        blocks = self._blocks(document)
        for key in ((1, 1), (2, 1), (3, 1), (7, 1)):
            self.assertEqual((blocks[key]['capture_class'], blocks[key]['study_class'], blocks[key]['reason']),
                             ('PICKUP', 'LV', zero_shot_policy.HEAD_REASON), key)
        self.assertEqual((blocks[4, 1]['capture_class'], blocks[4, 1]['reason']), (None, 'background_beats_vehicle'))
        self.assertEqual((blocks[1, 1]['agreement'], blocks[2, 1]['agreement']), ('same', 'different'))

    def test_an_unknown_rule_is_refused_before_the_model_loads(self):
        with self.assertRaisesRegex(ValueError, 'Unknown zero-shot decision rule'):
            self._run(policy_id='zero_shot_track_v1')
        self.factory.assert_not_called()

    def test_the_views_are_the_ones_the_recording_classifier_chooses(self):
        random = Random(7)
        tracks, frames = {}, defaultdict(list)
        for key in range(1, 13):
            first, observations = random.randrange(40), []
            for frame in range(first, first + random.randrange(1, 70)):
                left, top = random.choice((0.0, 0.002, random.uniform(0, 0.7))), random.choice((0.0, random.uniform(0, 0.7)))
                box = (left, top, min(1.0, left + random.uniform(0.01, 0.3)), min(1.0, top + random.uniform(0.01, 0.3)))
                confirmed = frame == first or random.random() < 0.8
                frames[frame].append([key, 'car', list(box), confirmed, True])
                if confirmed:
                    observations.append((frame, frame * 33_367, box))
            tracks[key] = observations
        projection = [(frame, frame * 33_367, Fraction(frame * 33_367, 1_000_000), frames[frame]) for frame in sorted(frames)]
        source = {'source_width': WIDTH, 'source_height': HEIGHT}
        with patch.object(recording_zero_shot.crops, '_projection_frames', lambda *_: iter(projection)):
            _, spans, _ = recording_zero_shot._track_spans(None, source, tracks, tracks, None)
            wanted = recording_zero_shot._wanted_crops(None, source, spans, None)
        recording_views = defaultdict(list)
        for frame in sorted(wanted):
            for key, bounds, box_size in wanted[frame]:
                recording_views[key].append((frame, bounds, box_size))
        field_views = {key: [(crop['frame'], crop['crop_bounds'], crop['box_size'])
                             for crop in field_zero_shot.chosen_crops(observations, width=WIDTH, height=HEIGHT)]
                       for key, observations in tracks.items()}
        self.assertEqual(field_views, dict(recording_views))
        self.assertTrue(any(len(views) == zero_shot_policy.MAX_VIEWS_PER_TRACK for views in field_views.values()))

    def test_each_view_records_its_frame_box_and_crop_digest(self):
        crops = self.root / 'crops'
        document = self._run(crops_directory=crops)
        block = self._blocks(document)[2, 1]
        chosen = field_zero_shot.chosen_crops(
            [(frame, frame * FRAME_US - FRAME_US, tuple(box_of(2))) for frame in range(3, 13)], width=WIDTH, height=HEIGHT)
        self.assertEqual([view['frame'] for view in block['views']], [crop['frame'] for crop in chosen])
        self.assertNotIn(1, [view['frame'] for view in block['views']])
        with self._picture() as image:
            for view, crop in zip(block['views'], chosen, strict=True):
                self.assertEqual((view['elapsed_us'], view['box'], view['crop_bounds']),
                                 (crop['elapsed_us'], box_of(2), list(crop['crop_bounds'])))
                self.assertEqual(view['crop_sha256'], hashlib.sha256(image.crop(crop['crop_bounds']).tobytes()).hexdigest())
                with Image.open(crops / f'track-2-frame-{view["frame"]}.png') as saved:
                    self.assertEqual(hashlib.sha256(saved.tobytes()).hexdigest(), view['crop_sha256'])
                self.assertGreater(view['class_scores']['BUS'], 0.9)
        self.assertEqual(document['crop_digest'], field_zero_shot.CROP_DIGEST)
        self.assertEqual(document['processing']['scored_views'], len(self.scored_columns))

    def test_a_linked_track_is_read_together_with_the_track_it_continues_as(self):
        block = self._blocks(self._run())[7, 1]
        frames = [view['frame'] for view in block['views']]
        self.assertEqual((block['observations_from'], block['source_track_ids']), ('first_pass_trace', [7, 8]))
        self.assertEqual(len(frames), 5)
        self.assertTrue(any(frame <= 5 for frame in frames) and any(frame >= 7 for frame in frames))

        self.final['links'] = []
        self._write_run()
        block = self._blocks(self._run())[7, 1]
        self.assertEqual(block['source_track_ids'], [7])
        self.assertTrue(all(view['frame'] <= 5 for view in block['views']))

    def test_rejected_crossings_are_left_out_and_never_scored(self):
        document = self._run()
        self.assertNotIn(REJECTED_TRACK, [row['track_id'] for row in document['events']])
        self.assertEqual(document['field']['rejected_crossings'], 1)
        self.assertNotIn(COLUMN_OF[REJECTED_TRACK], self.scored_columns)
        self.assertEqual(document['processing']['scored_tracks'], 8)

    def test_crossings_of_one_track_share_one_decision(self):
        blocks = self._blocks(self._run())
        self.assertEqual(blocks[1, 1], blocks[1, 2])
        self.assertEqual(self.scored_columns.count(COLUMN_OF[1]), 5)

    def test_an_added_crossing_is_read_from_its_support_boxes(self):
        block = self._blocks(self._run())[SUPPORTED_ADDITION, 1]
        self.assertEqual((block['observations_from'], block['source_track_ids']), ('recovery_support', []))
        self.assertEqual([view['frame'] for view in block['views']], [3, 5, 7])
        for view in block['views']:
            self.assertEqual((view['box'], view['elapsed_us']), (box_of(SUPPORTED_ADDITION), (view['frame'] - 1) * FRAME_US))

    def test_an_added_crossing_without_boxes_is_marked_not_classified(self):
        block = self._blocks(self._run())[BARE_ADDITION, 1]
        self.assertEqual(block, {'status': 'not_classified', 'study_class': None, 'capture_class': None,
                                 'reason': 'no_track_and_no_support_boxes', 'field_equivalent_class': None,
                                 'agreement': 'not_classified',
                                 'observations_from': None, 'source_track_ids': [], 'views': []})

    def test_totals_count_capture_classes_the_cross_table_and_named_unknowns(self):
        totals = self._run()['totals']
        class_map = zero_shot_policy.class_map()
        self.assertEqual(totals['crossings'], 10)
        self.assertEqual(list(totals['by_capture_class']), [*class_map, 'no_capture_class'])
        self.assertEqual({code: count for code, count in totals['by_capture_class'].items() if count},
                         {'MOTORCYCLE': 2, 'CAR': 2, 'VAN': 1, 'MINIBUS': 1, 'BUS': 1, 'no_capture_class': 3})
        table = totals['field_class_by_zero_shot_class']
        self.assertEqual(list(table), ['LV', 'MV', 'HV', 'MC', '3W', 'UNKNOWN'])
        self.assertEqual({field_class: {column: count for column, count in row.items() if count}
                          for field_class, row in table.items()},
                         {'LV': {'LV': 2, 'UNKNOWN': 1}, 'MV': {'MV': 1, 'HV': 1}, 'HV': {}, 'MC': {'MC': 1},
                          '3W': {'MC': 1}, 'UNKNOWN': {'MV': 1, 'UNKNOWN': 1, 'not_classified': 1}})
        self.assertEqual({field_class: {column: count for column, count in row.items() if count}
                          for field_class, row in totals['field_class_by_capture_class'].items()},
                         {'LV': {'CAR': 2, 'no_capture_class': 1}, 'MV': {'MINIBUS': 1, 'BUS': 1}, 'HV': {},
                          'MC': {'MOTORCYCLE': 1}, '3W': {'MOTORCYCLE': 1}, 'UNKNOWN': {'VAN': 1, 'no_capture_class': 2}})
        self.assertEqual((totals['field_unknown_crossings'], totals['field_unknown_crossings_named']), (3, 1))
        self.assertEqual(sum(totals['agreement'].values()), 10)
        self.assertEqual(totals['agreement']['same'], 4)

    def test_agreement_compares_the_field_class_with_the_zero_shot_answer_in_field_codes(self):
        four_classes = {'CAR': 'LV', 'MOTORCYCLE': 'MC', 'OTHER': None}
        with (patch.object(zero_shot_policy, 'class_map', return_value=four_classes),
              patch.object(zero_shot_policy, 'THREE_WHEELER_CLASS', None, create=True)):
            for field_class, equivalent_class, expected in (
                    ('LV', 'LV', 'same'), ('LV', 'MV', 'different'), ('UNKNOWN', 'HV', 'theirs_unknown'),
                    ('MC', 'UNKNOWN', 'ours_unknown'), ('UNKNOWN', 'UNKNOWN', 'both_unknown'),
                    ('3W', 'MC', 'theirs_three_wheeler'), ('3W', 'UNKNOWN', 'theirs_three_wheeler'),
                    ('LV', None, 'not_classified'), ('3W', None, 'not_classified')):
                with self.subTest(field_class=field_class, equivalent_class=equivalent_class):
                    self.assertEqual(field_zero_shot.agreement(field_class, equivalent_class), expected)
            self.assertEqual(field_zero_shot.field_equivalent_class(
                {'study_class': 'UNKNOWN', 'capture_class': None, 'reason': 'no_scored_views'}), 'UNKNOWN')
        unmapped = {'study_class': 'UNKNOWN', 'capture_class': 'THREE_WHEELER', 'reason': 'unmapped_vehicle_type'}
        with (patch.object(zero_shot_policy, 'class_map', return_value={**four_classes, 'THREE_WHEELER': None}),
              patch.object(zero_shot_policy, 'THREE_WHEELER_CLASS', 'THREE_WHEELER', create=True)):
            self.assertEqual(field_zero_shot.field_equivalent_class(unmapped), '3W')
            self.assertEqual(field_zero_shot.field_equivalent_class({**unmapped, 'capture_class': 'OTHER'}), 'UNKNOWN')
            self.assertEqual(field_zero_shot.field_equivalent_class(
                {'study_class': 'MC', 'capture_class': 'MOTORCYCLE', 'reason': 'highest_total_score'}), 'MC')
            for field_class, equivalent_class, expected in (
                    ('3W', '3W', 'same'), ('3W', 'MC', 'different'), ('MC', '3W', 'different'),
                    ('3W', 'UNKNOWN', 'ours_unknown'), ('UNKNOWN', '3W', 'theirs_unknown')):
                with self.subTest(field_class=field_class, equivalent_class=equivalent_class):
                    self.assertEqual(field_zero_shot.agreement(field_class, equivalent_class), expected)
        with (patch.object(zero_shot_policy, 'class_map', return_value={**four_classes, 'THREE_WHEELER': '3W'}),
              patch.object(zero_shot_policy, 'THREE_WHEELER_CLASS', None, create=True)):
            self.assertEqual(field_zero_shot.agreement('3W', '3W'), 'same')
            self.assertEqual(field_zero_shot.agreement('3W', 'MC'), 'different')
        self.assertEqual(set(field_zero_shot.AGREEMENTS), {'same', 'different', 'theirs_unknown', 'ours_unknown',
                                                           'both_unknown', 'theirs_three_wheeler', 'not_classified'})

    def test_a_run_made_from_other_inputs_is_refused_before_the_model_loads(self):
        def other_video():
            self.video.write_bytes(b'another video')

        def other_session():
            self.final['session'] = 'recording:other'
            (self.folder / 'final.json').write_text(json.dumps(self.final), encoding='utf8')

        def other_trace():
            with gzip.open(self.folder / 'frames.gz', 'wt', encoding='utf8') as stream:
                stream.write('[0,[]]\n')

        def other_first_pass():
            (self.folder / 'primary.json').write_text(json.dumps(self.primary, indent=1), encoding='utf8')

        def other_counts():
            self.final['counts']['LV'] += 1
            (self.folder / 'final.json').write_text(json.dumps(self.final), encoding='utf8')

        for change, message in ((other_video, 'Video is not the one'), (other_session, 'different sessions'),
                                (other_trace, 'Frame trace is not the one'), (other_first_pass, 'different first pass'),
                                (other_counts, 'counts differ')):
            with self.subTest(change=change.__name__):
                self.video.write_bytes(b'synthetic video')
                self.final['session'] = SESSION
                self._write_run()
                change()
                with self.assertRaisesRegex(ValueError, message):
                    self._run()
        self.factory.assert_not_called()

    def test_a_trace_that_is_short_or_confirms_an_unlisted_track_is_refused(self):
        self.trace_rows[3][1].append([98, 1, 0.8, 0.8, 0.85, 0.9])
        self._write_run()
        with self.assertRaisesRegex(ValueError, 'does not list'):
            self._run()
        self.trace_rows.pop()
        self.trace_rows[3][1].pop()
        self._write_run()
        with self.assertRaisesRegex(ValueError, 'every frame'):
            self._run()
        self.factory.assert_not_called()

    def test_decoded_frames_are_counted_from_one_and_must_match_the_run(self):
        class Container:
            def __init__(self, pictures):
                self.streams = SimpleNamespace(video=[SimpleNamespace(thread_type=None)])
                self.pictures = pictures

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def decode(self, stream):
                return iter(self.pictures)

        def pictures(count, size=(WIDTH, HEIGHT)):
            return [SimpleNamespace(width=size[0], height=size[1], to_image=lambda: Image.new('RGB', size))
                    for _ in range(count)]

        def decode(count, size=(WIDTH, HEIGHT)):
            with patch.dict(sys.modules, {'av': SimpleNamespace(open=lambda path, options: Container(pictures(count, size)))}):
                return [frame for frame, _ in DECODED_FRAMES(self.video, {2, 4}, 4, [WIDTH, HEIGHT])]

        self.assertEqual(decode(4), [2, 4])
        with self.assertRaisesRegex(ValueError, 'does not hold the frames'):
            decode(5)
        with self.assertRaisesRegex(ValueError, 'frame size differs'):
            decode(4, (320, 180))

    def test_the_result_is_written_once(self):
        output = self.root / 'crossings.json'
        document = self._run()
        field_zero_shot.publish(output, document)
        self.assertEqual(json.loads(output.read_bytes())['totals'], document['totals'])
        with self.assertRaises(FileExistsError):
            field_zero_shot.publish(output, document)


if __name__ == '__main__':
    unittest.main()
