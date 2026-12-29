from datetime import timedelta
from fractions import Fraction
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from PIL import Image

from study_classification import recording_zero_shot as zero_shot, zero_shot_policy
from study_classification.zero_shot_scorer import SIGLIP2

WIDTH, HEIGHT = 640, 360
MATCH, NO_MATCH, BACKGROUND_LOGIT = 4.0, -8.0, -6.0
# Each track's crop is painted with its own red level, which the stand-in scorer reads back.
RED_STEP = 20
SEEN_AS = {1: 'CAR', 2: 'VAN', 3: 'MOTORCYCLE', 4: 'BUS', 5: 'ARTICULATED_TRUCK', 6: None, 7: 'OTHER'}
# What the stand-in head says of each track's crops; it is sure enough to outweigh the stand-in prompt logits.
HEAD_SEES = {1: 'PICKUP', 2: 'VAN', 3: 'MOTORCYCLE', 4: 'BUS', 5: 'CAR', 6: 'CAR', 7: 'CAR'}
HEAD_SURE, HEAD_OTHERWISE = -1e-9, -40.0


class RecordingZeroShotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.run_id = str(UUID(int=17))
        self.directory = self.root / self.run_id
        self.trajectory = self.directory / 'trajectory-cache' / ('f' * 64 + '.ndjson')
        self.trajectory.parent.mkdir(parents=True)
        self.receipt = self.directory / zero_shot.ZERO_SHOT_RECEIPT_NAME
        self.clocks = [0, 3864, 7680, 11520, 15360, 19200, 23040, 26880, 30720, 32640, 34560]
        self.boxes = [(position / 10, .2, position / 10 + .08, .6) for position in range(1, 8)]
        labels = ['car', 'car', 'motorcycle', 'car', 'truck', 'motorcycle', 'person', 'truck', 'car']
        self.boxes.extend([self.boxes[-1], (.9, .2, .9, .6)])
        self.end = 2_250_000
        self.index_digest = 'b' * 64
        first_hit = 251_562
        self.tracks = {key: {'observed_label': label, 'track_id': str(UUID(int=key)),
                             'first_seen_us': 0, 'last_seen_us': 2_125_000, 'first_frame_id': 1,
                             'last_frame_id': 10, 'observation_count': 9}
                       for key, label in enumerate(labels, 1)}
        self.scope = {'start_us': 0, 'end_us': self.end + 1, 'observed_end_us': self.end,
                      'whole': True, 'partial': False}
        rows = [[track['track_id'], key, track['observed_label'], 0, 2_125_000, 1, 10, 9, False, first_hit]
                for key, track in self.tracks.items()]
        evidence = {'mode': 'observed_v1', 'scope': self.scope, 'index_receipt_sha256': self.index_digest,
                    'observed_frames': len(self.clocks), 'tracks': rows,
                    'intervals': [{'start_us': 0, 'end_us': self.end + 1, 'track_starts': 9,
                                   'motor_vehicle_track_starts': 8}]}
        self.observed_digest = hashlib.sha256(zero_shot.crops._canonical(evidence)).hexdigest()
        objects = [[key, label, box, True, True] for key, (label, box) in enumerate(zip(labels, self.boxes), 1)]
        frames = [[pts, timedelta(seconds=float(Fraction(pts, 15360))).microseconds + pts // 15360 * 1_000_000,
                   [], objects if pts in self.clocks[1:-1] else []]
                  for pts in self.clocks]
        content = b''.join(zero_shot.crops._canonical(frame) + b'\n' for frame in frames)
        self.trajectory.write_bytes(content)
        self.source = {'trajectory_bytes': len(content), 'trajectory_sha256': hashlib.sha256(content).hexdigest(),
                       'raw_log_sha256': 'd' * 64, 'source_width': WIDTH, 'source_height': HEIGHT, 'first_pts': 0,
                       'last_pts': self.clocks[-1], 'time_base_num': 1, 'time_base_den': 15360,
                       'frames': len(self.clocks)}
        self.run = {'run_id': self.run_id, 'session_id': str(UUID(int=18)), 'input_sha256': 'e' * 64,
                    'recording_pilot_policy': 'siglip2_zero_shot', 'worker_trace_sha256': self.source['raw_log_sha256']}
        self.fingerprint = {'run_receipts': {'run_manifest_sha256': 'a' * 64, 'final_status_sha256': 'c' * 64}}
        self.facts = {'classification_evidence': {'projection_id': self.trajectory.stem,
                       'trajectory_sha256': self.source['trajectory_sha256'],
                       'raw_log_sha256': self.source['raw_log_sha256']}}
        self.enterContext(patch.object(zero_shot.pilot, '_observed_inputs', return_value=(
            self.run, self.source, self.fingerprint, self.tracks, self.tracks, self.scope, self.observed_digest)))
        self.enterContext(patch.object(zero_shot.pilot, '_index_binding', return_value=self.index_digest))
        self.enterContext(patch.object(zero_shot.crops, '_visit_native_crops', self._visit_native))
        self.import_runtime = self.enterContext(patch.object(zero_shot, 'import_module', return_value=None))
        capture_codes = list(zero_shot_policy.class_map())
        self.scorer = Mock(checkpoint=SIGLIP2, device=SimpleNamespace(type='cuda'),
                           prompt_classes=[code for code in capture_codes for _ in range(2)],
                           further_labels=[label for label in zero_shot_policy.further_prompts() for _ in range(2)],
                           head_classes=[])
        self.truck_type_answer = 'ARTICULATED_TRUCK'
        self.scorer.encode.side_effect = self._encode
        self.factory = Mock(return_value=self.scorer)
        self.batch_sizes = []
        self.visited_pts = []

    def _native_frame(self):
        image = Image.new('RGB', (WIDTH, HEIGHT))
        for position in range(1, 8):
            left = position * WIDTH // 10
            image.paste((position * RED_STEP, 0, 0), (left - 6, 0, left + 58, HEIGHT))
        return image

    def _visit_native(self, media, wanted, clocks, run, source, fingerprint, visit, *, cancelled=None):
        self.assertEqual(media, self.directory / 'retained-input.mp4')
        self.assertEqual(clocks, self.clocks)
        for pts in clocks:
            zero_shot.crops._check_cancelled(cancelled)
            for item in wanted.pop(pts, ()):
                self.visited_pts.append(pts)
                with self._native_frame() as image:
                    visit(item, image)
        self.assertEqual(wanted, {})

    def _encode(self, images):
        self.batch_sizes.append(len(images))
        rows = []
        for image in images:
            track = round(image.getpixel((image.width // 2, image.height // 2))[0] / RED_STEP)
            seen = SEEN_AS[track]
            rows.append([MATCH if code == seen else NO_MATCH for code in self.scorer.prompt_classes]
                        + [BACKGROUND_LOGIT if contest == zero_shot_policy.BACKGROUND
                           else MATCH if answer == self.truck_type_answer else NO_MATCH
                           for contest, answer in self.scorer.further_labels]
                        + [HEAD_SURE if code == HEAD_SEES[track] else HEAD_OTHERWISE for code in self.scorer.head_classes])
        return rows

    def _run(self, **kwargs):
        return zero_shot.run_observed_zero_shot(self.directory, self.trajectory, self.facts, self.root,
                                                scorer_factory=self.factory, **kwargs)

    def test_publishes_one_row_for_every_motor_track_with_its_capture_class(self):
        result = self._run()
        self.assertEqual(json.loads(self.receipt.read_bytes()), result)
        payload = result['payload']
        self.assertEqual(payload['schema_version'], 6)
        self.assertEqual(payload['evidence'], self.facts['classification_evidence'])
        self.assertEqual(payload['model'], zero_shot.zero_shot_model('cuda'))
        self.assertEqual(payload['model']['repository'], 'google/siglip2-base-patch16-256')
        self.assertEqual(payload['policy'], zero_shot_policy.policy())
        self.assertEqual(result['payload_sha256'], hashlib.sha256(zero_shot.crops._canonical(payload)).hexdigest())
        rows = {row['source_track_id']: (row['study_class'], row['capture_class'], row['reason']) for row in payload['rows']}
        self.assertEqual(rows, {
            1: ('LV', 'CAR', 'highest_total_score'), 2: ('MV', 'VAN', 'highest_total_score'),
            3: ('MC', 'MOTORCYCLE', 'highest_total_score'), 4: ('HV', 'BUS', 'highest_total_score'),
            5: ('HV', 'ARTICULATED_TRUCK', 'truck_type_contest'),
            6: ('UNKNOWN', None, 'background_beats_vehicle'),
            8: ('UNKNOWN', 'OTHER', 'unmapped_vehicle_type'), 9: ('UNKNOWN', None, 'no_scored_views')})
        for row in payload['rows']:
            self.assertEqual(row['track_id'], self.tracks[row['source_track_id']]['track_id'])
        self.assertEqual(payload['processing']['scored_views'], 35)
        self.assertGreaterEqual(payload['processing']['scoring_ms'], 0)
        self.assertEqual(self.batch_sizes, [16, 16, 3])
        self.import_runtime.assert_called_once_with('av')
        self.factory.assert_called_once_with(self.root, 'cuda', None)
        with self.assertRaises(FileExistsError):
            self._run()
        self.assertEqual(json.loads(self.receipt.read_bytes()), result)

    def test_the_truck_type_contest_settles_a_track_the_vote_called_a_truck(self):
        for answer, expected in (('RIGID_TRUCK_AXLES_NOT_VISIBLE', ('HV', 'RIGID_TRUCK_AXLES_NOT_VISIBLE', 'truck_type_contest')),
                                 ('VAN', ('MV', 'VAN', 'truck_type_contest'))):
            with self.subTest(answer=answer):
                self.truck_type_answer = answer
                self.receipt.unlink(missing_ok=True)
                rows = {row['source_track_id']: (row['study_class'], row['capture_class'], row['reason'])
                        for row in self._run()['payload']['rows']}
                self.assertEqual(rows[5], expected)
                self.assertEqual(rows[2], ('MV', 'VAN', 'highest_total_score'))

    def test_a_three_wheeler_is_published_with_its_capture_class_and_no_study_class(self):
        with patch.dict(SEEN_AS, {2: 'THREE_WHEELER'}):
            rows = {row['source_track_id']: (row['study_class'], row['capture_class'], row['reason'])
                    for row in self._run()['payload']['rows']}
        self.assertEqual(rows[2], ('UNKNOWN', 'THREE_WHEELER', 'unmapped_vehicle_type'))
        self.assertEqual(rows[1], ('LV', 'CAR', 'highest_total_score'))

    def test_every_row_carries_a_reason_listed_for_its_study_class(self):
        for row in self._run()['payload']['rows']:
            self.assertIn(row['reason'], zero_shot_policy.REASONS[row['study_class']])

    def test_a_recording_sealed_for_the_trained_head_has_the_head_name_every_accepted_vehicle(self):
        head = zero_shot_policy.head()
        self.run['recording_pilot_policy'] = 'siglip2_trained_head'
        self.scorer.head_classes = list(head['classes'])
        payload = self._run()['payload']
        self.assertEqual(payload['policy'], zero_shot_policy.head_policy())
        self.assertEqual(payload['model'], zero_shot.zero_shot_model('cuda'))
        self.factory.assert_called_once_with(self.root, 'cuda', head)
        rows = {row['source_track_id']: (row['study_class'], row['capture_class'], row['reason']) for row in payload['rows']}
        by_head = 'trained_head_with_zero_shot_scores'
        self.assertEqual(rows, {
            1: ('LV', 'PICKUP', by_head), 2: ('MV', 'VAN', by_head), 3: ('MC', 'MOTORCYCLE', by_head),
            4: ('HV', 'BUS', by_head), 5: ('LV', 'CAR', by_head),
            6: ('UNKNOWN', None, 'background_beats_vehicle'),
            8: ('LV', 'CAR', by_head), 9: ('UNKNOWN', None, 'no_scored_views')})
        for row in payload['rows']:
            self.assertIn(row['reason'], zero_shot_policy.HEAD_REASONS[row['study_class']])

    def test_a_three_wheeler_is_not_renamed_by_the_trained_head(self):
        self.run['recording_pilot_policy'] = 'siglip2_trained_head'
        self.scorer.head_classes = list(zero_shot_policy.head()['classes'])
        with patch.dict(SEEN_AS, {2: 'THREE_WHEELER'}):
            rows = {row['source_track_id']: (row['study_class'], row['capture_class'], row['reason'])
                    for row in self._run()['payload']['rows']}
        self.assertEqual(rows[2], ('UNKNOWN', 'THREE_WHEELER', 'unmapped_vehicle_type'))

    def test_a_scorer_without_the_head_does_not_start_a_recording_sealed_for_it(self):
        self.run['recording_pilot_policy'] = 'siglip2_trained_head'
        with self.assertRaisesRegex(zero_shot.pilot.PilotModelError, 'could not start'):
            self._run()
        self.scorer.encode.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_a_scorer_with_a_head_does_not_start_a_recording_sealed_without_one(self):
        self.scorer.head_classes = list(zero_shot_policy.head()['classes'])
        with self.assertRaisesRegex(zero_shot.pilot.PilotModelError, 'could not start'):
            self._run()
        self.scorer.encode.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_the_votes_keep_the_sizes_and_the_logits_of_every_scored_crop(self):
        votes = zero_shot.CropVotes(self.scorer)
        with self._native_frame() as image:
            left = WIDTH // 10
            votes.visit((7, (left, 0, left + 40, 30), (30.5, 22.0)), image)
            votes.visit((7, (left, 0, left + 50, 300), (40.0, 250.0)), image)
        votes.flush()
        first, second = votes.views[7]
        self.assertEqual((first.crop_area, first.box_width, first.box_height), (1_200, 30.5, 22.0))
        self.assertEqual((second.crop_area, second.box_width, second.box_height), (15_000, 40.0, 250.0))
        self.assertEqual((first.class_logits['CAR'], first.class_logits['VAN'], first.background_logit),
                         (MATCH, NO_MATCH, BACKGROUND_LOGIT))
        self.assertEqual(list(first.truck_type_logits), ['ARTICULATED_TRUCK', 'RIGID_TRUCK_AXLES_NOT_VISIBLE', 'VAN', 'BUS'])
        self.assertAlmostEqual(first.truck_type_logits['ARTICULATED_TRUCK'], MATCH)
        self.assertGreater(first.class_scores['CAR'], 0.9)

    def test_the_decision_reads_the_tracked_box_of_every_view_in_source_pixels(self):
        with patch.object(zero_shot, 'track_decisions', wraps=zero_shot.track_decisions) as decisions:
            self._run()
        views = next(views for views in decisions.call_args.args[1].values() if views)
        self.assertEqual(len(views), 5)
        for view in views:
            self.assertAlmostEqual(view.box_width, 0.08 * WIDTH)
            self.assertAlmostEqual(view.box_height, 0.4 * HEIGHT)

    def test_scores_five_views_spread_over_each_track(self):
        self._run()
        self.assertEqual(sorted(set(self.visited_pts)), [3864, 11520, 19200, 23040, 30720])

    def test_policy_and_trace_are_checked_before_model_load(self):
        self.run['recording_pilot_policy'] = 'uvh26_revised_matching'
        with self.assertRaisesRegex(ValueError, 'differs from the sealed recording'):
            self._run()
        self.run['recording_pilot_policy'] = 'siglip2_zero_shot'
        self.run['worker_trace_sha256'] = 'a' * 64
        with self.assertRaisesRegex(ValueError, 'differs from the sealed recording'):
            self._run()
        self.factory.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_a_scorer_on_another_device_or_with_other_classes_does_not_start(self):
        self.scorer.device = SimpleNamespace(type='cpu')
        with self.assertRaisesRegex(zero_shot.pilot.PilotModelError, 'could not start'):
            self._run()
        self.scorer.device = SimpleNamespace(type='cuda')
        self.scorer.prompt_classes = ['CAR', 'BUS']
        with self.assertRaisesRegex(zero_shot.pilot.PilotModelError, 'could not start'):
            self._run()
        self.scorer.prompt_classes = list(zero_shot_policy.class_map())
        self.scorer.further_labels = [(zero_shot_policy.BACKGROUND, zero_shot_policy.BACKGROUND)]
        with self.assertRaisesRegex(zero_shot.pilot.PilotModelError, 'could not start'):
            self._run()
        self.scorer.encode.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_a_receipt_of_another_classifier_blocks_publication(self):
        (self.directory / zero_shot.pilot.UVH26_REVISED_RECEIPT_NAME).write_bytes(b'{}')
        with self.assertRaises(FileExistsError):
            self._run()
        self.factory.assert_not_called()

    def test_incomplete_batch_and_cancellation_publish_nothing(self):
        self.scorer.encode.side_effect = None
        self.scorer.encode.return_value = []
        with self.assertRaisesRegex(zero_shot.pilot.PilotModelError, 'scoring did not complete'):
            self._run()
        self.assertFalse(self.receipt.exists())

        self.scorer.encode.reset_mock(side_effect=True, return_value=True)
        self.scorer.encode.side_effect = self._encode
        with self.assertRaises(InterruptedError):
            self._run(cancelled=lambda: self.scorer.encode.called)
        self.assertFalse(self.receipt.exists())

    def test_wrong_saved_track_uuid_is_rejected_before_model_load(self):
        self.tracks[1]['track_id'] = str(UUID(int=33))
        with self.assertRaisesRegex(ValueError, 'Reconstructed observed facts differ'):
            self._run()
        self.factory.assert_not_called()
        self.assertFalse(self.receipt.exists())


if __name__ == '__main__':
    unittest.main()
