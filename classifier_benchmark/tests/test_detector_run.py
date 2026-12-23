"""The detector runner stores each view's raw label, tied to its track by the product's association rules."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from classifier_benchmark import contract, detector_run, extraction
from study_classification.uvh26_matching import matching_policy

WIDTH, HEIGHT = 1000, 500
CAR_TRACK, VAN_TRACK, BYSTANDER_TRACK = 4, 9, 12
CAR_BOX = (0.10, 0.20, 0.30, 0.60)
VAN_BOX = (0.50, 0.20, 0.80, 0.70)
FACTORY = 'classifier_benchmark.tests.test_detector_run:create_scripted_detector'
QUERY_FREE_FACTORY = 'classifier_benchmark.tests.test_detector_run:create_query_free_detector'
SCRIPT: dict[int, list] = {}
CREATED: list = []


class QueryFreeDetector:
    """Stands in for a detector that only reports finished detections."""

    def __init__(self, repo_root, device):
        self.provenance = {'model': 'scripted', 'device': device, 'class_ids': {2: 'Van', 1: 'Sedan', 3: 'Hatchback'}}
        self.batches = []
        CREATED.append((repo_root, device))

    def predict(self, images):
        self.batches.append(len(images))
        return [[detection for _, detection in SCRIPT[image]] for image in images]


class ScriptedDetector(QueryFreeDetector):
    """Stands in for the object create_detector returns: query evidence in, provenance out."""

    def predict(self, images):
        raise AssertionError('A detector with query evidence must be asked for it')

    def predict_query_evidence(self, images):
        self.batches.append(len(images))
        return [SCRIPT[image] for image in images]


def create_scripted_detector(repo_root, device):
    return ScriptedDetector(repo_root, device)


def create_query_free_detector(repo_root, device):
    return QueryFreeDetector(repo_root, device)


def scripted_frames(video, pixel_format, wanted_frame_indices):
    for frame_index in sorted(wanted_frame_indices):
        yield frame_index, frame_index * 512, frame_index


def pixel_box(box):
    left, top, right, bottom = box
    return [left * WIDTH, top * HEIGHT, right * WIDTH, bottom * HEIGHT]


def example_manifest():
    return {
        'schema_version': 1, 'dataset_id': 'example-clip',
        'source': {'file': 'data/media/example.mp4', 'sha256': 'a' * 64, 'license': 'CC-BY', 'attribution': 'Example author',
                   'frame_rate': 30.0, 'width': WIDTH, 'height': HEIGHT},
        'tracker': {'name': 'fixture'},
        'tracks': [
            {'track_id': 't000004', 'source_track_id': CAR_TRACK, 'views': [
                {'view_id': 'v00', 'frame_index': 3, 'box': pixel_box(CAR_BOX), 'crop': 'crops/t000004/v00.jpg'},
                {'view_id': 'v01', 'frame_index': 9, 'box': pixel_box(CAR_BOX), 'crop': 'crops/t000004/v01.jpg'},
                {'view_id': 'v02', 'frame_index': 15, 'box': pixel_box(CAR_BOX), 'crop': 'crops/t000004/v02.jpg'}]},
            {'track_id': 't000009', 'source_track_id': VAN_TRACK, 'views': [
                {'view_id': 'v00', 'frame_index': 9, 'box': pixel_box(VAN_BOX), 'crop': 'crops/t000009/v00.jpg'}]},
        ],
    }


def example_observations(bystander_box=None):
    """Sixteen frames in which both manifest tracks stand still, optionally beside a track outside the manifest."""
    objects = [extraction.TrackedObject(CAR_TRACK, 'car', 0.8, CAR_BOX, True),
               extraction.TrackedObject(VAN_TRACK, 'truck', 0.7, VAN_BOX, True)]
    if bystander_box is not None:
        objects.append(extraction.TrackedObject(BYSTANDER_TRACK, 'car', 0.4, bystander_box, True))
    header = {'schema_version': 1, 'source': {'frames': 16, 'sha256': 'a' * 64}}
    return extraction.StageOneRun(header, tuple(extraction.TrackedFrame(index, index * 512, tuple(objects))
                                                for index in range(16)))


class FactoryTests(unittest.TestCase):
    def test_resolves_a_dotted_path(self):
        self.assertIs(detector_run.load_factory(FACTORY), create_scripted_detector)

    def test_rejects_a_path_without_a_function_or_a_name_that_is_not_callable(self):
        for malformed in ('classifier_benchmark.tests.test_detector_run', ':create', 'classifier_benchmark.contract:'):
            with self.assertRaisesRegex(ValueError, 'package.module:function'):
                detector_run.load_factory(malformed)
        with self.assertRaisesRegex(ValueError, 'not a callable detector factory'):
            detector_run.load_factory('classifier_benchmark.tests.test_detector_run:WIDTH')

    def test_lists_labels_in_class_identifier_order(self):
        self.assertEqual(detector_run.label_space(QueryFreeDetector(None, 'cpu')), ['Sedan', 'Van', 'Hatchback'])

    def test_requires_the_detector_to_publish_its_labels(self):
        detector = QueryFreeDetector(None, 'cpu')
        del detector.provenance['class_ids']
        with self.assertRaisesRegex(ValueError, 'class_ids'):
            detector_run.label_space(detector)


class AssociationTests(unittest.TestCase):
    def setUp(self):
        self.rows = [(17, ('Sedan', 0.55, CAR_BOX)), (17, ('Hatchback', 0.45, CAR_BOX)), (40, ('Van', 0.90, VAN_BOX))]

    def test_folds_the_hypotheses_of_one_query_into_its_strongest_label(self):
        candidates = detector_run.query_candidates(self.rows)
        self.assertEqual(candidates, [(('Sedan', 0.55, CAR_BOX), {'Sedan': 0.55, 'Hatchback': 0.45}),
                                      (('Van', 0.90, VAN_BOX), {'Van': 0.90})])

    def test_a_folded_query_matches_where_its_separate_hypotheses_tie(self):
        boxes = {CAR_TRACK: CAR_BOX}
        separate = detector_run.detection_candidates(detection for _, detection in self.rows)
        self.assertEqual(detector_run.associate(boxes, separate), {})
        folded = detector_run.associate(boxes, detector_run.query_candidates(self.rows))
        self.assertEqual(folded[CAR_TRACK], {'label': 'Sedan', 'score': 0.55, 'scores': {'Sedan': 0.55, 'Hatchback': 0.45},
                                             'overlap': 1.0, 'rider_containment': False, 'box': CAR_BOX})

    def test_keeps_the_detector_scores_unrounded(self):
        score = 0.8777897953987122
        entry = detector_run.associate({CAR_TRACK: CAR_BOX}, [(('Sedan', score, CAR_BOX), {'Sedan': score, 'Van': 1 / 3})])
        self.assertEqual((entry[CAR_TRACK]['score'], entry[CAR_TRACK]['scores']), (score, {'Sedan': score, 'Van': 1 / 3}))

    def test_leaves_out_a_detection_below_the_product_score_floor(self):
        weak = matching_policy()['min_detection_score'] - 0.01
        self.assertEqual(detector_run.associate({CAR_TRACK: CAR_BOX}, [(('Sedan', weak, CAR_BOX), {'Sedan': weak})]), {})


class RunTests(unittest.TestCase):
    def setUp(self):
        SCRIPT.clear()
        CREATED.clear()
        SCRIPT.update({
            3: [(1, ('Sedan', 0.80, CAR_BOX))],
            9: [(1, ('Hatchback', 0.60, CAR_BOX)), (1, ('Sedan', 0.50, CAR_BOX)), (2, ('Van', 0.90, VAN_BOX))],
            15: [(5, ('Van', 0.95, (0.60, 0.05, 0.95, 0.15)))],
        })
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.dataset = Path(self.directory.name) / 'example-clip'
        self.manifest = example_manifest()
        contract.write_manifest(self.dataset, self.manifest)

    def run_detector(self, factory=FACTORY, **options):
        return detector_run.run_detector(self.dataset, factory=factory, run_id='scripted', device='cpu',
                                         repository_root=Path('/repository'), frame_source=scripted_frames, **options)

    def test_writes_raw_labels_through_the_contract(self):
        extraction.write_observations(self.dataset, example_observations())
        predictions = self.run_detector()
        saved = contract.load_predictions(self.dataset / 'predictions' / 'scripted.json', self.manifest)
        self.assertEqual(saved['tracks'], predictions['tracks'])
        self.assertEqual(saved['label_space'], ['Sedan', 'Van', 'Hatchback'])
        self.assertEqual(CREATED, [(Path('/repository'), 'cpu')])
        car_views = {entry['view_id']: entry for entry in saved['tracks']['t000004']}
        self.assertEqual((car_views['v00']['label'], car_views['v00']['score']), ('Sedan', 0.80))
        self.assertEqual((car_views['v01']['label'], car_views['v01']['score']), ('Hatchback', 0.60))
        self.assertEqual(car_views['v01']['scores'], {'Hatchback': 0.60, 'Sedan': 0.50})
        self.assertEqual((car_views['v01']['overlap'], car_views['v01']['rider_containment']), (1.0, False))
        self.assertEqual(car_views['v01']['box'], pixel_box(CAR_BOX))
        self.assertEqual(saved['tracks']['t000009'][0]['label'], 'Van')

    def test_a_view_without_an_associated_detection_has_no_entry(self):
        extraction.write_observations(self.dataset, example_observations())
        predictions = self.run_detector()
        self.assertEqual([entry['view_id'] for entry in predictions['tracks']['t000004']], ['v00', 'v01'])
        self.assertEqual(predictions['model']['run']['views'], 4)
        self.assertEqual(predictions['model']['run']['views_with_prediction'], 3)

    def test_a_track_outside_the_manifest_still_competes_for_the_detection(self):
        beside_the_car = (CAR_BOX[0] + 0.005, CAR_BOX[1], CAR_BOX[2] + 0.005, CAR_BOX[3])
        extraction.write_observations(self.dataset, example_observations(beside_the_car))
        predictions = self.run_detector()
        self.assertEqual(predictions['tracks']['t000004'], [])
        self.assertEqual([entry['label'] for entry in predictions['tracks']['t000009']], ['Van'])
        self.assertEqual(predictions['model']['association']['competing_boxes'], 'stage_one_observations')

    def test_falls_back_to_the_manifest_boxes_without_saved_observations(self):
        predictions = self.run_detector()
        self.assertEqual(predictions['model']['association']['competing_boxes'], 'manifest_views_only')
        self.assertEqual([entry['label'] for entry in predictions['tracks']['t000004']], ['Sedan', 'Hatchback'])

    def test_records_the_detector_and_the_association_policy(self):
        model = self.run_detector()['model']
        policy = matching_policy()
        self.assertEqual(model['factory'], FACTORY)
        self.assertEqual(model['detector']['model'], 'scripted')
        self.assertEqual(model['association']['rule'], 'study_classification.uvh26_matching.match_frame')
        self.assertEqual(model['association']['policy']['min_iou'], policy['min_iou'])
        self.assertEqual(model['association']['policy']['min_detection_score'], policy['min_detection_score'])
        self.assertEqual(model['association']['hypotheses'], 'folded_per_decoder_query')
        self.assertEqual(model['manifest_sha256'], extraction.file_sha256(self.dataset / 'manifest.json'))
        self.assertEqual((model['run']['frames'], model['run']['batch_size']), (3, 8))

    def test_a_run_too_large_for_the_reader_keeps_only_the_scores_that_can_count(self):
        SCRIPT[3] = [(1, ('Sedan', 0.80, CAR_BOX)), (1, ('Van', 0.10, CAR_BOX))]
        with patch.object(contract, 'MAX_BENCHMARK_JSON_BYTES', (self.dataset / 'manifest.json').stat().st_size):
            predictions = self.run_detector()
        saved = contract.load_predictions(self.dataset / 'predictions' / 'scripted.json', self.manifest)
        self.assertEqual(saved['tracks']['t000004'][0]['scores'], {'Sedan': 0.80})
        self.assertEqual(saved['tracks']['t000004'][1]['scores'], {'Hatchback': 0.60, 'Sedan': 0.50})
        self.assertEqual(saved['model']['association']['scores'], 'labels_at_or_above_min_detection_score')
        self.assertEqual(predictions['tracks'], saved['tracks'])

    def test_keeps_every_returned_score_when_the_file_is_readable(self):
        SCRIPT[3] = [(1, ('Sedan', 0.80, CAR_BOX)), (1, ('Van', 0.10, CAR_BOX))]
        predictions = self.run_detector()
        self.assertEqual(predictions['tracks']['t000004'][0]['scores'], {'Sedan': 0.80, 'Van': 0.10})
        self.assertEqual(predictions['model']['association']['scores'], 'every_label_returned_for_the_detection')

    def test_uses_plain_detections_from_a_detector_without_query_evidence(self):
        predictions = self.run_detector(QUERY_FREE_FACTORY, batch_size=2)
        self.assertEqual(predictions['model']['association']['hypotheses'], 'one_per_detection')
        self.assertEqual([entry['view_id'] for entry in predictions['tracks']['t000004']], ['v00'])
        self.assertEqual(predictions['model']['run']['batch_size'], 2)

    def test_refuses_observations_of_another_video(self):
        run = example_observations()
        extraction.write_observations(self.dataset, extraction.StageOneRun(
            {**run.header, 'source': {'frames': 16, 'sha256': 'b' * 64}}, run.frames))
        with self.assertRaisesRegex(ValueError, 'different video than the manifest'):
            self.run_detector()

    def test_refuses_a_view_whose_track_is_absent_from_the_saved_observations(self):
        run = example_observations()
        extraction.write_observations(self.dataset, extraction.StageOneRun(run.header, tuple(
            extraction.TrackedFrame(frame.frame_index, frame.pts, frame.objects[:1]) for frame in run.frames)))
        with self.assertRaisesRegex(ValueError, 't000009/v00 has no confirmed track box'):
            self.run_detector()


if __name__ == '__main__':
    unittest.main()
