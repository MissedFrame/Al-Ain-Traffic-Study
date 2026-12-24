"""The dataset builder turns stage-one observations into a manifest the same way every time."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from classifier_benchmark import contract, extraction
from study_classification.uvh26_matching import matching_policy

SESSION = '11111111-2222-4333-8444-555555555555'
WIDTH, HEIGHT = 1920, 1080
FRAME_RATE = 30
TICKS_PER_FRAME = 512
LONG_CAR, SHORT_CAR, PERSON, TENTATIVE_CAR, FLICKERING_TRUCK = 1, 2, 3, 4, 5
FLICKERING_FRAMES = (4, 10, 16, 22)
LIVE_ARGUMENTS = {
    'engine': 'openvino', 'device': 'cpu', 'cpu_threads': 4, 'cpu_core_type': 'any', 'input_size': 640,
    'tracker_type': 'motion', 'tracker_profile': 'standard', 'detection_profile': 'standard',
    'inference_requests': 1,
}
RECORDING_ARGUMENTS = {
    'engine': 'openvino', 'device': 'cpu', 'cpu_threads': 6, 'cpu_core_type': 'performance', 'input_size': 1280,
    'tracker_type': 'motion', 'tracker_profile': 'confirmed-relative-center', 'detection_profile': 'standard',
    'inference_requests': 1,
}


def header(frame_count, sha256='a' * 64):
    return {
        'schema_version': 1,
        'source': {'file': 'data/media/example.mp4', 'sha256': sha256, 'frame_rate': float(FRAME_RATE), 'width': WIDTH,
                   'height': HEIGHT, 'frames': frame_count, 'time_base_numerator': 1,
                   'time_base_denominator': FRAME_RATE * TICKS_PER_FRAME},
        'stage_one': {'tracker': {'name': 'fixture', 'min_hits': 3}, 'detector': {'weights': 'example.onnx'}},
    }


def example_run(frame_count=60):
    """A car crossing the picture, a truck detected only now and then, and three tracks the builder must leave out."""
    frames = []
    for frame_index in range(frame_count):
        left = 0.20 + 0.0005 * frame_index
        objects = [extraction.TrackedObject(LONG_CAR, 'car', 0.80, (left, 0.40, left + 0.10, 0.55), frame_index >= 2),
                   extraction.TrackedObject(PERSON, 'person', 0.60, (0.02, 0.50, 0.05, 0.70), frame_index >= 2)]
        if frame_index in FLICKERING_FRAMES:
            objects.append(extraction.TrackedObject(FLICKERING_TRUCK, 'truck', 0.50, (0.70, 0.10, 0.90, 0.30), True))
        if frame_index < 8:
            objects.append(extraction.TrackedObject(SHORT_CAR, 'car', 0.70, (0.60, 0.70, 0.70, 0.85), frame_index >= 2))
        if frame_index < 2:
            objects.append(extraction.TrackedObject(TENTATIVE_CAR, 'car', 0.30, (0.40, 0.10, 0.45, 0.16), False))
        frames.append(extraction.TrackedFrame(frame_index, frame_index * TICKS_PER_FRAME, tuple(objects)))
    return extraction.StageOneRun(header(frame_count), tuple(frames))


def build(run=None):
    return extraction.build_manifest(run or example_run(), dataset_id='example-clip', source_license='CC-BY',
                                     source_attribution='Example author')


class RecordingWorker:
    """Stands in for vision/worker.py: remembers how it was called and emits one empty frame."""
    CLASSES = ('person', 'car')

    def _load_otvision(self, weights, **arguments):
        self.load_arguments = arguments
        settings = SimpleNamespace(conf=0.25, iou=0.45, img_size=arguments['input_size'])
        detector = SimpleNamespace(config=SimpleNamespace(yolo_config=settings))
        trackers = SimpleNamespace(config={'algorithm': 'fixture'})
        return detector, trackers, {'model': 'fixture detector', 'tracker': 'fixture tracker', 'device': 'cpu'}

    def run_worker(self, source, *, emit, session_id, **arguments):
        self.run_arguments = arguments
        emit({'type': 'ready', 'session_id': session_id})
        emit({'type': 'frame', 'frame_id': 1, 'width': WIDTH, 'height': HEIGHT, 'objects': [],
              'source_time': {'pts': 0, 'time_base_num': 1, 'time_base_den': FRAME_RATE * TICKS_PER_FRAME}})
        return 0


def stage_one(**options):
    """Run stage one against the stand-in worker; returns the worker and the run."""
    worker = RecordingWorker()
    decoder = MagicMock()
    decoder.open.return_value.__enter__.return_value.streams.video = [SimpleNamespace(average_rate=Fraction(FRAME_RATE))]
    with tempfile.TemporaryDirectory() as directory:
        video, weights = Path(directory) / 'example.mp4', Path(directory) / 'example.onnx'
        video.write_bytes(b'not really a video')
        weights.write_bytes(b'not really a model')
        with patch.dict(sys.modules, {'av': decoder, 'worker': worker}):
            return worker, extraction.run_stage_one(video, weights, **options)


class StageOneProfileTests(unittest.TestCase):
    def test_the_live_profile_is_the_default_and_keeps_the_product_defaults(self):
        worker, run = stage_one()
        self.assertEqual(extraction.STAGE_ONE_PROFILES['live']['arguments'], LIVE_ARGUMENTS)
        self.assertEqual(extraction.STAGE_ONE_PROFILES['live']['weights'], 'models/weights/yolov8n.onnx')
        self.assertEqual(worker.load_arguments, LIVE_ARGUMENTS)
        self.assertEqual({key: worker.run_arguments[key] for key in LIVE_ARGUMENTS}, LIVE_ARGUMENTS)
        self.assertIsNone(worker.run_arguments['recording_model_sha256'])
        self.assertEqual(run.header['stage_one']['profile'], 'live')
        self.assertEqual(run.header['stage_one']['arguments'], {**LIVE_ARGUMENTS, 'opencv_threads': 1})

    def test_the_recording_profile_runs_what_review_studio_runs_on_an_imported_recording(self):
        digest = 'c' * 64
        worker, run = stage_one(profile='recording', recording_model_sha256=digest)
        self.assertEqual(extraction.STAGE_ONE_PROFILES['recording']['weights'], 'models/weights/candidates/yolov8m-1280.onnx')
        self.assertEqual(worker.load_arguments, RECORDING_ARGUMENTS)
        self.assertEqual({key: worker.run_arguments[key] for key in RECORDING_ARGUMENTS}, RECORDING_ARGUMENTS)
        self.assertEqual(worker.run_arguments['recording_model_sha256'], digest)
        self.assertEqual(run.header['stage_one']['profile'], 'recording')
        self.assertEqual(run.header['stage_one']['arguments'], {**RECORDING_ARGUMENTS, 'opencv_threads': 1})
        self.assertEqual(run.header['stage_one']['detector']['input_size'], 1280)

    def test_both_profiles_analyse_every_frame_offline_in_this_process(self):
        for profile in extraction.STAGE_ONE_PROFILES:
            worker, run = stage_one(profile=profile)
            self.assertTrue(worker.run_arguments['offline'])
            self.assertIsNone(worker.run_arguments['max_frames'])
            self.assertEqual(len(run.frames), 1)

    def test_rejects_an_unknown_profile(self):
        with self.assertRaisesRegex(ValueError, 'Unknown stage-one profile'):
            stage_one(profile='tiled')

    def test_the_manifest_names_the_profile_its_tracks_came_from(self):
        _, run = stage_one(profile='recording')
        frames = example_run().frames
        source = {**run.header['source'], 'frames': len(frames)}
        manifest = build(extraction.StageOneRun({**run.header, 'source': source}, frames))
        self.assertEqual(manifest['tracker']['profile'], 'recording')
        self.assertEqual(manifest['tracker']['arguments'], {**RECORDING_ARGUMENTS, 'opencv_threads': 1})


class WorkerMessageTests(unittest.TestCase):
    def message(self, track_id=f'{SESSION}:7'):
        return {'type': 'frame', 'frame_id': 1, 'source_time': {'pts': 0},
                'objects': [{'track_id': track_id, 'label': 'truck', 'confidence': 0.61234,
                             'box': [0.1, 0.2, 0.3, 0.4], 'confirmed': True, 'observed': True}]}

    def test_keeps_the_tracked_boxes_under_a_zero_based_frame_index(self):
        frame = extraction.tracked_frame(self.message(), SESSION)
        self.assertEqual((frame.frame_index, frame.pts), (0, 0))
        self.assertEqual(frame.objects, (extraction.TrackedObject(7, 'truck', 0.61234, (0.1, 0.2, 0.3, 0.4), True),))

    def test_rejects_a_track_from_another_session(self):
        with self.assertRaisesRegex(ValueError, 'not an observation of this session'):
            extraction.tracked_frame(self.message('99999999-2222-4333-8444-555555555555:7'), SESSION)


class ObservationFileTests(unittest.TestCase):
    def test_round_trips_and_writes_the_same_bytes_every_time(self):
        run = example_run()
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            first_path = extraction.write_observations(Path(first), run)
            second_path = extraction.write_observations(Path(second), run)
            self.assertEqual(extraction.read_observations(Path(first)), run)
            self.assertEqual(first_path.read_bytes(), second_path.read_bytes())

    def test_a_manifest_from_the_saved_file_has_the_same_bytes_as_one_from_the_run(self):
        run = example_run()
        with tempfile.TemporaryDirectory() as directory:
            extraction.write_observations(Path(directory), run)
            self.assertEqual(json.dumps(build(extraction.read_observations(Path(directory)))), json.dumps(build(run)))

    def test_rejects_a_file_that_misses_a_frame(self):
        run = example_run()
        with tempfile.TemporaryDirectory() as directory:
            extraction.write_observations(Path(directory), extraction.StageOneRun(run.header, run.frames[:-1]))
            with self.assertRaisesRegex(ValueError, 'every source frame exactly once'):
                extraction.read_observations(Path(directory))


class MinimumEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.policy = matching_policy()
        self.separation = self.policy['min_view_separation_us']
        self.span = self.policy['min_support_span_us']

    def test_needs_enough_separated_observations_over_the_support_span(self):
        enough = [0, self.separation, 2 * self.separation, self.span]
        self.assertTrue(extraction.has_minimum_classifier_evidence(enough, self.policy))
        self.assertFalse(extraction.has_minimum_classifier_evidence([0, self.span], self.policy))
        self.assertFalse(extraction.has_minimum_classifier_evidence([0, self.separation, self.span - 1], self.policy))

    def test_adjacent_frames_do_not_count_as_separate_views(self):
        crowded = [0, 1, 2, 3, self.span]
        self.assertFalse(extraction.has_minimum_classifier_evidence(crowded, self.policy))


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.manifest = build()
        self.car, self.truck = self.manifest['tracks']
        self.selection = self.manifest['tracker']['view_selection']

    def test_satisfies_the_contract_and_is_reproducible(self):
        self.assertIs(contract.validate_manifest(self.manifest), self.manifest)
        self.assertEqual(build(), self.manifest)

    def test_keeps_only_confirmed_motor_tracks_long_enough_to_classify(self):
        self.assertEqual([track['track_id'] for track in self.manifest['tracks']], ['t000001', 't000005'])
        self.assertEqual((self.car['source_track_id'], self.car['observed_label']), (LONG_CAR, 'car'))
        self.assertEqual((self.car['first_frame_index'], self.car['last_frame_index']), (2, 59))
        self.assertEqual((self.car['confirmed_observations'], self.car['duration_us']), (58, 1_900_000))
        passage = self.manifest['tracker']['passage_rule']
        self.assertEqual((passage['tracks_seen'], passage['tracks_kept']), (5, 2))
        self.assertEqual(passage['tracks_dropped'], {
            'never_confirmed': 1, 'not_a_motor_vehicle_label': 1, 'shorter_than_minimum_classifier_evidence': 1})

    def test_takes_independent_views_from_the_frames_production_scores_first(self):
        frames = [view['frame_index'] for view in self.car['views']]
        self.assertEqual([view['view_id'] for view in self.car['views']], [f'v{index:02d}' for index in range(10)])
        self.assertEqual(frames[1:], list(range(9, 60, 6)))
        self.assertIn(frames[0], (2, 3))
        separation = self.selection['min_view_separation_us']
        self.assertEqual((self.selection['first_interval_us'], separation), (100_000, 200_000))
        stamps = [round(frame * 1_000_000 / FRAME_RATE) for frame in frames]
        self.assertTrue(all(later - earlier >= separation for earlier, later in zip(stamps, stamps[1:])))

    def test_prefers_the_schedule_with_the_better_views(self):
        chosen, other = self.car['views'][0]['frame_index'], 5 - self.car['views'][0]['frame_index']
        run = example_run()
        frames = list(run.frames)
        car = frames[other].objects[0]
        confident = extraction.TrackedObject(car.source_track_id, car.label, 0.99, car.box, car.confirmed)
        frames[other] = extraction.TrackedFrame(other, frames[other].pts, (confident, *frames[other].objects[1:]))
        manifest = build(extraction.StageOneRun(run.header, tuple(frames)))
        self.assertEqual(manifest['tracks'][0]['views'][0]['frame_index'], other)
        self.assertNotEqual(other, chosen)

    def test_a_track_absent_from_the_scored_frames_draws_on_all_its_frames(self):
        self.assertEqual([view['frame_index'] for view in self.truck['views']], list(FLICKERING_FRAMES))
        self.assertEqual(self.selection['fallback_tracks'], 1)

    def test_caps_a_long_track_at_evenly_spread_views(self):
        manifest = build(example_run(frame_count=900))
        frames = [view['frame_index'] for view in manifest['tracks'][0]['views']]
        limit = manifest['tracker']['view_selection']['max_views_per_track']
        self.assertEqual((len(frames), limit, manifest['tracker']['view_selection']['capped_tracks']), (96, 96, 1))
        self.assertEqual(frames, sorted(set(frames)))
        self.assertLessEqual(frames[0], 3)
        self.assertGreaterEqual(frames[-1], 894)
        gaps = [later - earlier for earlier, later in zip(frames, frames[1:])]
        self.assertGreaterEqual(min(gaps), 6)
        self.assertLessEqual(max(gaps), 13)

    def test_stores_the_tight_box_in_source_pixels_and_a_crop_path_per_view(self):
        view = self.car['views'][1]
        left = 0.20 + 0.0005 * view['frame_index']
        self.assertEqual(view, {'view_id': 'v01', 'frame_index': 9, 'crop': 'crops/t000001/v01.jpg',
                                'box': [round(left * WIDTH, 3), 432.0, round((left + 0.10) * WIDTH, 3), 594.0]})

    def test_records_where_the_tracks_came_from(self):
        tracker = self.manifest['tracker']
        self.assertEqual(tracker['tracker'], {'name': 'fixture', 'min_hits': 3})
        self.assertEqual(tracker['detector'], {'weights': 'example.onnx'})
        self.assertEqual(tracker['observations'], extraction.OBSERVATIONS_NAME)
        self.assertEqual(self.selection['rule'], 'vision.uvh_view_selection.select_views')
        self.assertEqual(tracker['crops'], {'margin_fraction': 0.15, 'jpeg_quality': 95})


class CropTests(unittest.TestCase):
    def test_groups_crops_by_the_frame_they_come_from(self):
        manifest = build()
        wanted = extraction.wanted_crops(manifest)
        views = manifest['tracks'][0]['views']
        self.assertEqual(sorted(wanted), sorted(view['frame_index'] for track in manifest['tracks'] for view in track['views']))
        crop, bounds = wanted[views[0]['frame_index']][0]
        self.assertEqual(crop, views[0]['crop'])
        self.assertEqual(bounds, extraction.crop_bounds(views[0]['box'], WIDTH, HEIGHT))


class BuildDatasetTests(unittest.TestCase):
    def test_rebuilds_the_manifest_from_saved_observations(self):
        with tempfile.TemporaryDirectory() as directory:
            dataset = Path(directory) / 'example-clip'
            video = Path(directory) / 'example.mp4'
            video.write_bytes(b'not really a video')
            run = example_run()
            run = extraction.StageOneRun(header(len(run.frames), hashlib.sha256(video.read_bytes()).hexdigest()), run.frames)
            extraction.write_observations(dataset, run)
            with patch.object(extraction, 'write_crops', return_value=14) as write_crops:
                manifest = extraction.build_dataset(video, dataset, weights=Path('unused.onnx'), dataset_id='example-clip',
                                                    source_license='CC-BY', source_attribution='Example author',
                                                    reuse_observations=True)
            self.assertEqual(contract.load_manifest(dataset), manifest)
            self.assertEqual(write_crops.call_args.args[:3], (video, dataset, manifest))
            self.assertEqual(write_crops.call_args.args[3][3], 3 * TICKS_PER_FRAME)

    def test_runs_stage_one_with_the_chosen_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            dataset, video, weights = (Path(directory) / name for name in ('example-clip', 'example.mp4', 'example.onnx'))
            run = example_run()
            with patch.object(extraction, 'run_stage_one', return_value=run) as run_stage_one, \
                    patch.object(extraction, 'write_crops', return_value=14):
                extraction.build_dataset(video, dataset, weights=weights, dataset_id='example-clip',
                                         source_license='CC-BY', source_attribution='Example author',
                                         profile='recording', recording_model_sha256='c' * 64)
                self.assertEqual(run_stage_one.call_args.args, (video, weights))
                self.assertEqual(run_stage_one.call_args.kwargs,
                                 {'profile': 'recording', 'recording_model_sha256': 'c' * 64, 'progress': None})
                extraction.build_dataset(video, dataset, weights=weights, dataset_id='example-clip',
                                         source_license='CC-BY', source_attribution='Example author')
                self.assertEqual(run_stage_one.call_args.kwargs,
                                 {'profile': 'live', 'recording_model_sha256': None, 'progress': None})

    def test_refuses_to_reuse_observations_of_another_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            dataset = Path(directory) / 'example-clip'
            video = Path(directory) / 'example.mp4'
            video.write_bytes(b'not really a video')
            run = example_run()
            saved = header(len(run.frames), hashlib.sha256(video.read_bytes()).hexdigest())
            saved['stage_one']['profile'] = 'recording'
            extraction.write_observations(dataset, extraction.StageOneRun(saved, run.frames))
            with self.assertRaisesRegex(ValueError, 'recording profile'):
                extraction.build_dataset(video, dataset, weights=Path('unused.onnx'), dataset_id='example-clip',
                                         source_license='CC-BY', source_attribution='Example author',
                                         reuse_observations=True)
            with patch.object(extraction, 'write_crops', return_value=14):
                manifest = extraction.build_dataset(video, dataset, weights=Path('unused.onnx'), dataset_id='example-clip',
                                                    source_license='CC-BY', source_attribution='Example author',
                                                    reuse_observations=True, profile='recording')
            self.assertEqual(manifest['tracker']['profile'], 'recording')

    def test_refuses_observations_of_another_video(self):
        with tempfile.TemporaryDirectory() as directory:
            dataset = Path(directory) / 'example-clip'
            video = Path(directory) / 'example.mp4'
            video.write_bytes(b'a different video')
            extraction.write_observations(dataset, example_run())
            with self.assertRaisesRegex(ValueError, 'different video'):
                extraction.build_dataset(video, dataset, weights=Path('unused.onnx'), dataset_id='example-clip',
                                         source_license='CC-BY', source_attribution='Example author',
                                         reuse_observations=True)


if __name__ == '__main__':
    unittest.main()
