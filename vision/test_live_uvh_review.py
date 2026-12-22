"""Exercise the query-review sidecar without a camera, CUDA or a survey store."""

from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import numpy as np

from vision.live_uvh import DelayDetector, LEGACY_POLICY_ID, LiveUVH, POLICY_ID, _Votes, policy_sha256
from vision.live_uvh_child import serve
from vision.live_uvh_review import MAX_EXAMPLES, ReviewVotes, compare_queries, open_review
from vision.test_live_uvh import BOX, SEDAN, SID, TRUCK, frame, metadata
from study_classification.uvh26_detector import _merge_query_detections
from study_classification.uvh26_matching import matching_policy


VAN = 'Van', .88, BOX
MUV = 'MUV', .4, BOX


def ambiguous(detection=VAN):
    return [(12, detection), (12, MUV)]


class QueryComparisonTests(unittest.TestCase):
    def test_standard_production_and_review_agree_with_independent_matchers(self):
        """A v3 official vote is identical with or without the optional report."""
        for adaptive in (False, True):
            stream = StringIO()
            review = ReviewVotes(SID, stream, hz=10, adaptive=adaptive)
            revised = _Votes(SID)
            legacy = _Votes(SID)
            for n in (0, 2, 4, 5, 7, 9):
                sample = frame(n)
                rows = [(1, VAN)] if n in (0, 9) else ambiguous()
                old, new, _ = compare_queries(rows)
                legacy.score(sample, old)
                self.assertEqual(review.score(sample, rows), revised.score(sample, new))
            self.assertEqual(review.expire(), revised.expire())
            row = json.loads(stream.getvalue())
            self.assertEqual(row['policy_sha256'], policy_sha256(10))
            self.assertEqual(row['policy_id'], POLICY_ID)
            self.assertEqual((row['study_class'], row['supporting_views']), ('MV', 5))
            self.assertEqual(row['legacy']['study_class'], legacy.tracks[1].decision[0])
            self.assertEqual(row['legacy']['study_class'], 'UNKNOWN')
            self.assertEqual(row['legacy']['supporting_views'], 2)
            self.assertEqual(row['candidate_class'], 'MV')
            self.assertIsNone(row['recovery_class'])
            self.assertEqual('adaptive' in row, adaptive)

    def test_standard_protocol_keeps_competing_queries_and_ambiguity(self):
        class Detector:
            def predict_query_evidence(self, images):
                return [rows]

        for rows, expected in [(ambiguous(), [VAN]), ([(2, VAN), (4, MUV)], [VAN, MUV]),
                               (ambiguous(('Van', .59, BOX)), [('Van', .59, BOX), MUV])]:
            output = BytesIO()
            serve(BytesIO(b'[1,1,1]\n\x00\x00\x00'), output, Detector())
            self.assertEqual(json.loads(output.getvalue().splitlines()[-1]),
                             json.loads(json.dumps([1, expected])))

    def test_true_query_only(self):
        base, alternate, details = compare_queries([(4, VAN), (1, MUV)])
        self.assertEqual(base, [VAN, MUV])
        self.assertEqual(alternate, base)
        self.assertFalse(details)
        base, alternate, details = compare_queries(ambiguous())
        self.assertEqual(base, [VAN, MUV])
        self.assertEqual(alternate, [VAN])
        self.assertEqual(details[0]['query_id'], 12)
        self.assertAlmostEqual(details[0]['margin'], .48)

    def test_thresholds_mapped_winner_and_same_class_runner(self):
        for leader, score, runner, changes in [
            ('Truck', .65, .45, True), ('Truck', .649, .4, False),
            ('Truck', .8, .601, False), ('MUV', .99, .4, False),
            ('Van', .8, .8, False),
        ]:
            with self.subTest(leader=leader, score=score, runner=runner):
                rows = [(11, (leader, score, BOX)), (11, ('Sedan', runner, BOX))]
                base, revised, details = compare_queries(rows)
                self.assertEqual(len(base), 2)
                self.assertEqual(len(revised), 1 if changes else 2)
                self.assertEqual(bool(details), changes)
        rows = [(1, SEDAN), (1, ('SUV', .91, BOX)), (1, MUV),
                (2, ('Bus', .5, BOX)), (2, TRUCK), (2, ('Van', .34, BOX))]
        base, revised, details = compare_queries(rows)
        self.assertEqual(base, [SEDAN, ('SUV', .91, BOX), MUV, TRUCK])
        self.assertEqual(revised, [SEDAN, TRUCK])
        self.assertEqual(len(details), 1)

    def test_inconsistent_evidence_cannot_issue_an_opinion(self):
        for rows in [[(1, VAN), (1, ('MUV', .4, (0., 0., 1., 1.)))],
                     [(True, VAN)], [(-1, VAN)], [(1, ('Van', float('nan'), BOX))]]:
            with self.assertRaises(ValueError):
                compare_queries(rows)

    def test_private_protocol_includes_query_ids_once(self):
        class Model:
            calls = 0

            def predict_query_evidence(self, images):
                if images[0].shape == (360, 640, 3):
                    return [[]]
                self.calls += 1
                self.pixel = images[0][0, 0].tolist()
                return [[*ambiguous(), (7, ('SUV', .34, BOX))]]

        output, model = BytesIO(), Model()
        serve(BytesIO(b'[9,1,1]\n\x01\x02\x03'), output, model, review=True)
        ready, record = output.getvalue().splitlines()
        self.assertEqual((ready, model.calls, model.pixel), (b'ready', 1, [3, 2, 1]))
        self.assertEqual(json.loads(record), json.loads(json.dumps([9, ambiguous()])))


class TrackReviewTests(unittest.TestCase):
    def setUp(self):
        self.stream = StringIO()
        self.review = ReviewVotes(SID, self.stream, hz=10, legacy=True)
        self.production = _Votes(SID)
        self.shadow = _Votes(SID)

    def submit(self, sample, queries):
        official, candidate, _ = compare_queries(queries)
        expected = self.production.score(sample, official)
        self.assertEqual(self.review.score(sample, queries), expected)
        self.shadow.score(sample, candidate)
        for key, state in self.shadow.tracks.items():
            trial = self.review.alternates.get(key)
            self.assertEqual(trial.track if trial else self.review.tracks[key], state)

    def finish(self):
        self.assertEqual(self.review.expire(), self.production.expire())
        self.assertFalse(self.review.alternates)
        record, = self.stream.getvalue().splitlines()
        row = json.loads(record)
        self.assertIs(row['review_only'], True)
        self.assertEqual(row['track_id'], SID + ':1')
        return row

    def test_independent_views_endpoint_and_final_support(self):
        for n in (0, 2, 4, 5):
            self.submit(frame(n), ambiguous())
        row = self.finish()
        self.assertEqual((row['study_class'], row['recovery_class']), ('UNKNOWN', 'MV'))
        self.assertEqual(row['candidate_supporting_views'], 3)
        self.assertEqual(row['candidate_support_span_us'], 500000)
        self.assertEqual(row['candidate_raw_labels'], {'Van': 3})
        self.assertAlmostEqual(row['candidate_score'], .88)
        self.assertIsNone(row['score'])
        self.assertEqual(row['examples'][0]['hypotheses'], [['Van', .88], ['MUV', .4]])

    def test_candidate_never_replaces_a_known_class(self):
        for n in (0, 2, 5, 7):
            self.submit(frame(n), [(2, SEDAN)])
        self.assertFalse(self.review.alternates)
        for n in range(9, 32, 2):
            self.submit(frame(n), ambiguous())
        row = self.finish()
        self.assertEqual(row['study_class'], 'LV')
        self.assertEqual(row['supporting_views'], 4)
        self.assertAlmostEqual(row['score'], .93)
        self.assertEqual(row['candidate_class'], 'MV')
        self.assertIsNone(row['recovery_class'])
        self.assertEqual(len(row['examples']), MAX_EXAMPLES)
        self.assertEqual(row['recovered_matches'], 12)

    def test_two_vehicles_still_compete_and_no_shortcut_on_timing(self):
        for n in (0, 2, 5):
            sample = frame(n)
            sample.objects[2] = ('person', BOX)
            self.submit(sample, ambiguous())
        for n in (6, 7, 8, 9):
            self.submit(frame(n), ambiguous())
        row = self.finish()
        self.assertEqual(row['candidate_independent_views'], 2)
        self.assertIsNone(row['recovery_class'])

    def test_neither_family_veto_can_be_bypassed(self):
        for n in (0, 2, 5):
            self.submit(frame(n), ambiguous(TRUCK))
        self.assertEqual(self.review.alternates[1].track.decision, ('UNKNOWN', 'car_to_heavy_vehicle'))
        self.review.clear()
        self.shadow.clear()
        self.production.clear()
        for n in (0, 2, 5):
            self.submit(frame(n), [(7, ('Two-wheeler', .89, BOX))])
        for n in range(7, 23, 2):
            self.submit(frame(n), ambiguous())
        row = self.finish()
        self.assertEqual(row['reason'], 'motorcycle_family_conflict')
        self.assertEqual(row['candidate_class'], 'MV')
        self.assertIsNone(row['recovery_class'])

    def test_reset_discards_late_evidence_and_expiry_writes_once(self):
        for n in (0, 3, 6):
            self.submit(frame(n), ambiguous())
        self.submit(frame(1, epoch='second'), [(3, SEDAN)])
        self.assertFalse(self.review.alternates)
        self.assertEqual(self.review.expire(3_100_001), self.production.expire(3_100_001))
        row = self.finish()
        self.assertEqual(row['epoch'], 'second')
        self.assertEqual(row['candidate_class'], 'UNKNOWN')
        self.assertEqual(row['candidate_supporting_views'], 1)
        self.assertIsNone(row['recovery_class'])

    def test_varied_tracks_equal_independent_baseline_and_full_shadow(self):
        rng = Random(26)
        policy = matching_policy()
        boxes = [BOX, (.4, .1, .8, .6), (.42, .1, .82, .6)]
        labels = ['SUV', 'Sedan', 'LCV', 'Van', 'Truck', 'MUV', 'Two-wheeler']
        for n in range(96):
            sample = frame(n)
            sample.objects = {i: (label, box) for i, (label, box) in
                              enumerate(zip(['car', 'truck', 'motorcycle'], boxes), 1)}
            rows = []
            for query, box in enumerate(boxes):
                rows.extend((query, (label, rng.uniform(.25, .99), box))
                            for label in rng.sample(labels, rng.randrange(4)))
            rng.shuffle(rows)
            merged = _merge_query_detections([q for q, _ in rows], [d for _, d in rows],
                                              policy['min_detection_score'], policy['class_map'])
            self.assertEqual(compare_queries(rows)[0],
                             [d for d in merged if d[1] >= policy['min_detection_score']])
            self.submit(sample, rows)
        self.assertEqual(self.review.expire(), self.production.expire())
        self.assertEqual(len(self.stream.getvalue().splitlines()), 3)


class SidecarTests(unittest.TestCase):
    def test_only_explicit_simulation_can_use_legacy_matching(self):
        class Model:
            def predict_query_evidence(self, images):
                return [ambiguous()]

            def predict_query_aware(self, images):
                return [[VAN, MUV]]

        # Exercise the in-memory inference protocol and the real threaded
        # handoff, without a GPU, a video source or a sidecar file.
        for simulate, marker in ((False, '1'), (True, ''), (True, '1')):
            legacy = bool(simulate and marker)
            expected = LEGACY_POLICY_ID if legacy else POLICY_ID
            done, packets = Event(), []

            def emit(packet):
                packets.append(packet)
                if packet['metrics']['scored']:
                    done.set()

            def child(root, *, review, legacy):
                self.assertFalse(review)
                detector = DelayDetector(0)
                sink = BytesIO()
                serve(BytesIO(b'[1,1,1]\n\x00\x00\x00'), sink, Model(), legacy=legacy)
                detector.predict = lambda _: json.loads(sink.getvalue().splitlines()[-1])[1]
                return detector

            with patch.dict(os.environ, TRAFFIC_UVH_LEGACY_MATCHING=marker, TRAFFIC_UVH_REVIEW_PATH='',
                            TRAFFIC_COMPARE_UVH='1'), patch('vision.live_uvh._Cuda', side_effect=child):
                worker = LiveUVH(Path.cwd(), SID, emit, simulate_live=simulate)
                self.assertFalse(worker._compare)
                worker.start()
                try:
                    self.assertTrue(worker.ready.wait(2))
                    for n in (0, 2, 5):
                        done.clear()
                        worker.submit_frame(np.zeros((2, 2, 3), dtype=np.uint8), metadata(n))
                        self.assertTrue(done.wait(2))
                finally:
                    worker.close()
            self.assertEqual(packets[-1]['state'], 'stopped')
            self.assertEqual(packets[-1]['metrics']['scored'], 3)
            self.assertTrue(all(p['policy_id'] == expected for p in packets))
            self.assertTrue(all(p['policy_sha256'] == policy_sha256(10, expected) for p in packets))
            last = [r for p in packets for r in p['updates']][-1]
            self.assertEqual(last['study_class'], 'UNKNOWN' if legacy else 'MV')
            self.assertEqual(last['supporting_views'], 0 if legacy else 3)

    def test_confined_exclusive_creation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / 'output/vision/review.ndjson'
            path.parent.mkdir(parents=True)
            for rejected in [root/'x.ndjson', Path('review.ndjson'), path.with_suffix('.png'),
                             path.parent/'..'/'escape.ndjson']:
                with self.assertRaises(ValueError):
                    open_review(root, rejected)
            with open_review(root, path) as file:
                file.write('original')
            with self.assertRaises(FileExistsError):
                open_review(root, path)
            self.assertEqual(path.read_text(), 'original')

    def test_live_worker_uses_sidecar_only_when_requested(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / 'output/vision/review.ndjson'
            path.parent.mkdir(parents=True)
            messages = []
            detector = DelayDetector(0)
            with patch.dict(os.environ, TRAFFIC_UVH_REVIEW_PATH=str(path)), \
                    patch('vision.live_uvh._Cuda', return_value=detector) as child, \
                    patch.object(detector, 'predict', return_value=ambiguous()) as inference:
                worker = LiveUVH(root, SID, messages.append)
                child.assert_called_once_with(root, review=True, legacy=False)
                worker.start()
                try:
                    self.assertTrue(worker.ready.wait(2))
                    worker.submit_frame(np.zeros((2, 2, 3), dtype=np.uint8), metadata(0))
                finally:
                    worker.close()
                inference.assert_called_once()
                self.assertEqual(messages[-1]['state'], 'stopped')
                self.assertEqual(messages[-1]['updates'][0]['study_class'], 'UNKNOWN')
                self.assertNotIn('candidate', json.dumps(messages))
                row = json.loads(path.read_text())
                self.assertEqual(row['recovered_matches'], 1)
                self.assertIsNone(row['recovery_class'])
                retry = LiveUVH(root, SID, messages.append)
                retry.start()
                self.assertTrue(retry.finished.wait(2))
                retry.close()
                self.assertEqual(messages[-1]['state'], 'unavailable')
                self.assertEqual(messages[-1]['metrics']['errors'], 1)
                self.assertEqual(row, json.loads(path.read_text()))
