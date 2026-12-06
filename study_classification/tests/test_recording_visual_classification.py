from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from PIL import Image

from study_classification import recording_visual_classification as pilot
from study_classification import recording_observed_confidence
from study_classification.visual_pilot import SUBTYPE_CLASSES


def _scores(subtype):
    return {name: .90 if name == subtype else .10 / (len(SUBTYPE_CLASSES) - 1) for name in SUBTYPE_CLASSES}


class SyntheticScorer:
    def __init__(self, _model_dir, *, threads):
        self.outputs = iter((('passenger_car',) * 3, ('van',) * 3, ('tanker',) * 3, ('motorcycle',) * 3,
                             ('suv', 'van', 'suv')))

    def score(self, images):
        return [_scores(subtype) for _, subtype in zip(images, next(self.outputs), strict=True)]


class SyntheticSpecialist:
    runtime = {'id': pilot.MODEL_ID, 'revision': pilot.MODEL_REVISION, 'weights_sha256': pilot.MODEL_SHA256}

    def __init__(self, _model_dir, *, threads):
        pass

    def score(self, images):
        return [{'original_prompt_scores': _scores('passenger_car'), 'body_cosines': {'LV': .5, 'MV': .2}}
                for image in images]


class RecordingVisualPilotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.run = {'run_id': str(UUID(int=15)), 'session_id': str(UUID(int=16)), 'input_sha256': 'a' * 64,
                    'state': 'completed', 'retention': {'bytes': 500}}
        self.scope = {'start_us': 0, 'end_us': 900_001, 'observed_end_us': 900_000, 'whole': True, 'partial': False}
        self.track_job = self.root / 'job'
        self.trajectory = self.root / 'trajectory-cache' / 'trace.ndjson'
        self.output = self.root / pilot.RECEIPT_NAME
        self.tracks = {i: {'track_id': str(UUID(int=i)), 'observed_label': label, 'first_seen_us': 0,
                           'last_seen_us': 900_000, 'first_frame_id': 1, 'last_frame_id': 3, 'observation_count': 3}
                       for i, label in enumerate(('car', 'truck', 'truck', 'motorcycle', 'car', 'car', 'person'), 1)}
        self.source = {'source_width': 500, 'source_height': 500, 'frames': 3, 'last_elapsed_us': 900_000}
        self.fingerprint = {'run_receipts': {'run_manifest_sha256': 'b' * 64, 'final_status_sha256': 'c' * 64}}
        self.index_sha = 'x' * 64
        self.evidence = {'mode': 'observed_v1', 'index_receipt_sha256': self.index_sha, 'scope': self.scope,
                         'observed_frames': 3, 'intervals': [{'start_us': 0, 'end_us': 900_001,
                                                             'track_starts': 7, 'motor_vehicle_track_starts': 6}],
                         'tracks': [[str(UUID(int=i)), i, row['observed_label'], 0, 900_000, 1, 3, 3, False, 0]
                                    for i, row in self.tracks.items()]}
        self.observed_sha = hashlib.sha256(json.dumps(self.evidence, sort_keys=True,
                                                      separators=(',', ':')).encode('ascii')).hexdigest()

    def _mock_observations(self, _trajectory, _source, _tracks, *, labels, first_hits, cancelled=None):
        self.assertIn('motorcycle', labels)
        self.assertNotIn('person', labels)
        first_hits.update(dict.fromkeys(self.tracks, 0))
        views = [pilot.crops.View(pts, stamp, (.1, .1, .25, .25), 75, False)
                 for pts, stamp in enumerate((0, 450_000, 900_000))]
        return [0, 1, 2], {i: views if i < 6 else views[:2] for i in range(1, 7)}

    def _mock_decode(self, _media, stage, rows, *_args, **_kwargs):
        for row in rows:
            for index, crop in enumerate(row['crops']):
                path = stage / crop['path']
                path.parent.mkdir(exist_ok=True)
                with Image.new('RGB', (75, 75), (index * 60, 35, 140)) as image:
                    image.save(path)
                crop['sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()

    def _mock_run_inputs(self):
        self.enterContext(patch.object(pilot.crops, '_sealed_inputs', return_value=(
            self.run, self.tracks, self.source, self.fingerprint, 'd' * 64)))
        self.enterContext(patch.object(pilot, '_step_one', return_value=(self.scope, self.observed_sha, self.index_sha)))
        self.enterContext(patch.object(pilot.crops, '_candidate_views', side_effect=self._mock_observations))
        self.enterContext(patch.object(pilot.crops, '_decode_crops', side_effect=self._mock_decode))

    def _run(self, scorer_factory=SyntheticScorer):
        return pilot.run_pilot(self.root, self.trajectory, self.track_job, self.root, scorer_factory=scorer_factory)

    def test_fractional_native_time_matches_worker_rounding_but_facts_use_exact_floor(self):
        trace = self.root / 'fractional-clock.ndjson'
        rows = [[0, 0, [], []], [3864, 251563, [], [[1, 'car', [.2, .2, .4, .4], True, True]]]]
        data = b''.join(pilot.crops._canonical(row) + b'\n' for row in rows)
        trace.write_bytes(data)
        source = {'trajectory_bytes': len(data), 'trajectory_sha256': hashlib.sha256(data).hexdigest(),
                  'source_width': 500, 'source_height': 500, 'time_base_num': 1, 'time_base_den': 15360,
                  'first_pts': 0, 'last_pts': 3864, 'frames': 2}
        first_hits = {}
        clocks, observed = pilot.crops._candidate_views(trace, source, {1: self.tracks[1]}, first_hits=first_hits)
        self.assertEqual(clocks, [0, 3864])
        self.assertEqual(observed[1][0].elapsed_us, 251563)
        self.assertEqual(first_hits, {1: 251562})

    def test_publishes_all_motor_tracks_with_exact_binding_and_abstentions(self):
        self._mock_run_inputs()
        receipt = self._run()
        self.assertEqual(json.loads(self.output.read_bytes()), receipt)
        payload = receipt['payload']
        self.assertEqual(payload['observed_facts_sha256'], self.observed_sha)
        self.assertEqual(payload['scope'], {'start_us': 0, 'end_us': 900_001})
        self.assertEqual(payload['model'], {'model_id': pilot.MODEL_ID, 'weights_sha256': pilot.MODEL_SHA256})
        self.assertEqual([row['source_track_id'] for row in payload['rows']], list(range(1, 7)))
        self.assertEqual(Counter(row['study_class'] for row in payload['rows']),
                         {'LV': 1, 'MV': 1, 'HV': 1, 'MC': 1, 'UNKNOWN': 2})
        self.assertEqual([row['reason'] for row in payload['rows'][-2:]], ['inconsistent_subtype', 'insufficient_views'])
        self.assertEqual(hashlib.sha256(pilot.crops._canonical(payload)).hexdigest(), receipt['payload_sha256'])
        saved = self.output.read_bytes()
        with self.assertRaises(FileExistsError):
            self._run()
        self.assertEqual(self.output.read_bytes(), saved)

    def test_model_loading_and_scoring_fail_without_a_receipt(self):
        self._mock_run_inputs()

        def missing_model(_model_dir, *, threads):
            raise FileNotFoundError('fixture model failure')

        class FailedInference(SyntheticScorer):
            def score(self, images):
                raise RuntimeError('fixture scoring failure')

        for scorer in (missing_model, FailedInference):
            with self.subTest(scorer=scorer), self.assertRaises(pilot.PilotModelError):
                self._run(scorer)
            self.assertFalse(self.output.exists())

    def test_process_snapshot_publishes_without_an_export_job(self):
        directory = self.root / self.run['run_id']
        trajectory = directory / 'trajectory-cache' / 'trace.ndjson'
        trajectory.parent.mkdir(parents=True)
        facts = {'run_id': self.run['run_id'], 'facts_mode': 'observed_v1', 'scope': self.scope,
                 'observed_facts_sha256': self.observed_sha,
                 'summary': {'observed_frames': 3, 'motor_vehicle_tracks': 6, 'selected_tracks': 7},
                 'tracks': [{'source_track_id': key, **row} for key, row in self.tracks.items()]}
        self.run['persisted_tracks'] = 7
        self.enterContext(patch.object(pilot.crops, '_sealed_run', return_value=(self.run, {})))
        self.enterContext(patch.object(pilot.crops, '_sealed_projection', return_value=(
            self.source, self.fingerprint)))
        self.enterContext(patch.object(pilot, '_index_binding', return_value=self.index_sha))
        self.enterContext(patch.object(pilot.crops, '_candidate_views', side_effect=self._mock_observations))
        self.enterContext(patch.object(pilot.crops, '_decode_crops', side_effect=self._mock_decode))
        output = directory / pilot.RECEIPT_NAME
        with self.assertRaises(InterruptedError):
            pilot.run_observed_pilot(self.root, trajectory, facts, self.root, cancelled=lambda: True,
                                    scorer_factory=SyntheticScorer)
        self.assertFalse(output.exists())
        changed = {**facts, 'tracks': [{**facts['tracks'][0], 'track_id': str(UUID(int=40))}, *facts['tracks'][1:]]}
        with self.assertRaisesRegex(ValueError, 'Reconstructed observed facts differ'):
            pilot.run_observed_pilot(self.root, trajectory, changed, self.root, scorer_factory=SyntheticScorer)
        self.assertFalse(output.exists())
        receipt = pilot.run_observed_pilot(self.root, trajectory, facts, self.root, scorer_factory=SyntheticScorer)
        self.assertEqual(json.loads(output.read_bytes()), receipt)
        self.assertEqual(Counter(row['study_class'] for row in receipt['payload']['rows']),
                         {'LV': 1, 'MV': 1, 'HV': 1, 'MC': 1, 'UNKNOWN': 2})
        self.assertFalse(self.track_job.exists())

    def test_recording_limits_admit_full_thirty_minutes_and_two_thousand_tracks(self):
        run = {**self.run, 'retention': {'bytes': 3_483_809_995, 'duration_seconds': 1800}}
        scope = {**self.scope, 'observed_end_us': 1_800_000_000, 'end_us': 1_800_000_001}
        source = {**self.source, 'frames': 54_000}
        pilot._check_limits(run, scope, source, 2_000)
        with self.assertRaises(pilot.PilotUnsupported):
            pilot._check_limits(run, scope, source, 2_001)
        with self.assertRaises(pilot.PilotUnsupported):
            pilot._check_limits(run, {**scope, 'observed_end_us': 1_800_000_001}, source, 2_000)
        with self.assertRaises(pilot.PilotUnsupported):
            pilot._check_limits({**run, 'retention': {'bytes': 3_500_000_000, 'duration_seconds': 1800.01}},
                                scope, source, 2_000)

    def test_recording_with_unknown_duration_uses_verified_observed_end(self):
        run = {**self.run, 'retention': {'bytes': 3_483_809_995, 'duration_seconds': None}}
        pilot._check_limits(run, self.scope, self.source, 6)
        with self.assertRaises(pilot.PilotUnsupported):
            pilot._check_limits(run, {**self.scope, 'observed_end_us': 1_800_000_001}, self.source, 6)

    def test_tampered_observed_facts_and_unsupported_run_do_not_publish(self):
        self._mock_run_inputs()
        with patch.object(pilot, '_step_one', return_value=(self.scope, 'bad', self.index_sha)):
            with self.assertRaisesRegex(ValueError, 'differ from the completed Step 1 report'):
                self._run()
        with patch.object(pilot, '_step_one', side_effect=pilot.PilotUnsupported('bounded fixture')):
            with self.assertRaises(pilot.PilotUnsupported):
                self._run()
        self.assertFalse(self.output.exists())

    def test_publication_cannot_replace_an_existing_receipt(self):
        self.output.write_bytes(b'existing')
        with self.assertRaises(FileExistsError):
            pilot._publish(self.output, {'fixture': 1})
        self.assertEqual(self.output.read_bytes(), b'existing')
        self.assertEqual(list(self.root.iterdir()), [self.output])

    def test_receipt_versions_share_one_exclusive_publication_guard(self):
        adaptive = self.root / pilot.ADAPTIVE_RECEIPT_NAME
        with ThreadPoolExecutor(max_workers=1) as pool, pilot._publication_guard(self.root):
            attempt = pool.submit(pilot._publish, adaptive, {'fixture': 2})
            with self.assertRaises(OSError):
                attempt.result(timeout=5)
        self.assertFalse(adaptive.exists())
        pilot._publish(self.output, {'fixture': 1})
        with self.assertRaises(FileExistsError):
            pilot._publish(adaptive, {'fixture': 2})
        self.assertFalse(adaptive.exists())

    def test_adaptive_observed_pilot_publishes_bound_v2_and_preserves_abstentions(self):
        directory = self.root / self.run['run_id']
        trajectory = directory / 'trajectory-cache' / ('3' * 64 + '.ndjson')
        trajectory.parent.mkdir(parents=True)
        tracks, source = self.tracks, dict(self.source, first_pts=0, last_pts=900,
                                          raw_log_sha256='4' * 64, time_base_num=1, time_base_den=1000)
        objects = [[key, track['observed_label'], [.1, .1, .3, .3] if key == 1
                    else [.7, .7, .71, .71], True, True] for key, track in tracks.items()]
        data = b''.join(pilot.crops._canonical([pts, pts * 1_000, [], objects]) + b'\n'
                        for pts in (0, 450, 900))
        trajectory.write_bytes(data)
        source.update(trajectory_sha256=hashlib.sha256(data).hexdigest(), trajectory_bytes=len(data))

        def detector(*_args, **_kwargs):
            for pts in (0, 450, 900):
                yield pts, {key: {'tracked_label': label, 'label': label, 'box': box,
                                  'confidence': .9, 'confirmed': True, 'observed': True}
                            for key, label, box, _, _ in objects}

        def native(_media, wanted, clocks, _run, _source, _fingerprint, visit, **_kwargs):
            self.assertEqual(clocks, [0, 450, 900])
            for index, pts in enumerate(clocks):
                with Image.new('RGB', (500, 500), (50 * index, 120, 190)) as image:
                    for item in wanted.pop(pts):
                        visit(item, image)
            self.assertFalse(wanted)

        self.enterContext(patch.object(pilot, '_observed_inputs', return_value=(
            self.run, source, self.fingerprint, tracks, tracks, self.scope, self.observed_sha)))
        self.enterContext(patch.object(pilot, '_index_binding', return_value=self.index_sha))
        self.enterContext(patch.object(recording_observed_confidence, 'iter_observed_detector_frames', detector))
        self.enterContext(patch.object(pilot.crops, '_visit_native_crops', native))
        adaptive_output = directory / pilot.ADAPTIVE_RECEIPT_NAME

        with patch.object(pilot, '_adaptive_policy', side_effect=[{'policy_id': 'A'}, {'policy_id': 'B'}]):
            with self.assertRaisesRegex(ValueError, 'changed during scoring'):
                pilot.run_observed_pilot(self.root, trajectory, {}, self.root, policy='adaptive',
                                         scorer_factory=SyntheticSpecialist)
        self.assertFalse(adaptive_output.exists())

        receipt = pilot.run_observed_pilot(self.root, trajectory, {}, self.root, policy='adaptive',
                                           scorer_factory=SyntheticSpecialist)
        self.assertEqual(json.loads(adaptive_output.read_bytes()), receipt)
        self.assertEqual(receipt['payload']['schema_version'], 2)
        self.assertEqual(receipt['payload']['policy'], pilot._adaptive_policy())
        self.assertEqual(receipt['payload']['evidence'], {'projection_id': '3' * 64,
                         'raw_log_sha256': source['raw_log_sha256'], 'trajectory_sha256': source['trajectory_sha256']})
        self.assertEqual(Counter(row['study_class'] for row in receipt['payload']['rows']), {'LV': 1, 'UNKNOWN': 5})
        self.assertFalse((directory / pilot.RECEIPT_NAME).exists())
        with self.assertRaises(FileExistsError):
            pilot.run_observed_pilot(self.root, trajectory, {}, self.root)

    def test_adaptive_workload_ignores_selector_rejected_views_and_enforces_both_caps(self):
        sample = {'width_px': 40, 'height_px': 60, 'boundary': False, 'overlap_fraction': .25}
        clipped = {**sample, 'boundary': True}
        overlap = {**sample, 'overlap_fraction': .50}
        motor = {1: {'observed_label': 'car'}, 2: {'observed_label': 'motorcycle'}}
        candidates = {1: [sample, clipped, overlap], 2: [overlap, clipped]}
        self.assertEqual(pilot._scorable_adaptive_views(motor, candidates), {1: [sample], 2: [overlap]})
        with patch.object(pilot, 'MAX_ADAPTIVE_SCORED_VIEWS', 1):
            with self.assertRaisesRegex(pilot.PilotUnsupported, 'CPU classification workload bound'):
                pilot._scorable_adaptive_views(motor, candidates)
        with patch.object(pilot, 'MAX_ADAPTIVE_CROP_PIXELS', 4_799):
            with self.assertRaisesRegex(pilot.PilotUnsupported, 'CPU classification workload bound'):
                pilot._scorable_adaptive_views(motor, candidates)
