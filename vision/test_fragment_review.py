"""Pure CPU tests for advisory links between two independently scored tracks."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from vision.fragment_review import link_fragments


SESSION = 'cfaba688-6c59-42d4-8c3b-f248f9855cdc'
EPOCH = 'A'
SOURCE, SUCCESSOR, NEIGHBOR = [SESSION + ':' + key for key in ('15', '32', '40')]


def sample(key, stamp, label='truck', *, confirmed=True, dx=0):
    left = .15 + stamp*.12 + dx
    top = .21 + stamp*.15
    return dict(track_id=key, label=label, detector_label=label, observed=True,
                confirmed=confirmed, box=[left, top, left+.20, top+.27])


def frame(t, *objects, epoch=EPOCH):
    return dict(type='frame', session_id=SESSION, source_time=dict(relative_seconds=t, epoch=epoch),
                objects=list(objects))


class FragmentReviewTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.replay = Path(folder.name)
        self.data = self.replay/'observations.ndjson'
        self.events = [dict(track_id=SOURCE, epoch=EPOCH, source_seconds=1.2,
                            detector='truck', last_estimate='UNKNOWN')]
        self.source = dict(track_id=SOURCE, study_class='UNKNOWN', candidate_class='UNKNOWN',
                           reason='conflicting_study_classes', votes={'HV': 3, 'MV': 4},
                           raw_labels={'Truck': 3, 'LCV': 4}, independent_views=7, supporting_views=4)
        self.successor = dict(track_id=SUCCESSOR, study_class='HV', candidate_class='HV',
                              reason='consistent_track_votes', votes={'HV': 3},
                              raw_labels={'Bus': 1, 'Truck': 2}, independent_views=3,
                              supporting_views=3, support_span_us=600_000, score=.88)
        self.tracks = {(EPOCH, '15'): self.source, (EPOCH, '32'): self.successor}

    def frames(self, gap=.08):
        first = [frame(n/25, sample(SOURCE, n/25)) for n in range(41)]
        second = []
        for n in range(20):
            stamp = 1.6 + gap + n/25
            second.append(frame(stamp, sample(SUCCESSOR, stamp, 'bus', confirmed=n >= 2)))
        return first + second

    def review(self, frames=None):
        self.data.write_text(''.join(json.dumps(r)+'\n' for r in frames or self.frames()), encoding='utf8')
        return link_fragments(self.replay, self.events, self.tracks)

    def test_advisory_support_is_successor_only_and_inputs_do_not_change(self):
        before = deepcopy((self.events, self.tracks))
        frames = self.frames(gap=.12)
        # An unrelated moving car in another lane does not prevent review.
        for row in frames:
            row['objects'].append(sample(NEIGHBOR, row['source_time']['relative_seconds'], 'car', dx=.32))
        results = self.review(frames)
        unchanged = self.data.read_bytes()
        self.assertEqual(set(results), {SOURCE})
        link = results[SOURCE]
        self.assertEqual((link['method'], link['study_class'], link['successor']),
                         ('fragment_link', 'HV', SUCCESSOR))
        self.assertTrue(link['review_only'])
        self.assertEqual((link['supporting_views'], link['support_span_us']), (3, 600_000))
        self.assertEqual(link['audit']['gap_us'], 120_000)
        self.assertAlmostEqual(link['audit']['forward_iou'], 1)
        self.assertAlmostEqual(link['audit']['backward_iou'], 1)
        self.assertEqual(link_fragments(self.replay, self.events, self.tracks), results)
        self.assertEqual((self.events, self.tracks), before)
        self.assertEqual(self.data.read_bytes(), unchanged)

    def test_no_guessing_from_non_heavy_or_unreliable_sources(self):
        for change in [dict(study_class='HV'), dict(candidate_class='MV'),
                       dict(truncated=True), dict(consistent_heavy=False), dict(method='truck_consensus'),
                       dict(audit={'competitor_veto': True}),
                       dict(reason='car_to_heavy_vehicle'), dict(reason='insufficient_agreeing_views'),
                       dict(votes={'LV': 4, 'HV': 3}, raw_labels={'Truck': 3, 'Sedan': 4}),
                       dict(votes={'HV': 6, 'MV': 1}, raw_labels={'Truck': 6, 'LCV': 1}, supporting_views=6),
                       dict(raw_labels={'Truck': 2, 'Bus': 1, 'LCV': 4}),
                       dict(raw_labels={}), dict(independent_views=8)]:
            with self.subTest(change=change):
                self.tracks[EPOCH, '15'] = self.source | change
                self.assertEqual(self.review(), {})

    def test_successor_must_have_its_own_consistent_class_and_span(self):
        for change in [dict(study_class='UNKNOWN'), dict(reason='motorcycle_family_conflict'),
                       dict(truncated=True), dict(consistent_heavy=False),
                       dict(candidate_class='LV'), dict(raw_labels={'Bus': 3}),
                       dict(support_span_us=499_999), dict(support_span_us=1_000_000),
                       dict(votes={'MV': 1, 'HV': 3}, raw_labels={'LCV': 1, 'Truck': 3}, independent_views=4),
                       dict(votes={'HV': 2}, raw_labels={'Truck': 2}, independent_views=2, supporting_views=2),
                       dict(votes={'HV': 5}, raw_labels={'Truck': 5}, independent_views=5, supporting_views=5),
                       dict(track_id=NEIGHBOR)]:
            with self.subTest(change=change):
                self.tracks[EPOCH, '32'] = self.successor | change
                self.assertEqual(self.review(), {})
        del self.tracks[EPOCH, '32']
        self.assertEqual(self.review(), {})

    def test_multiple_crossings_or_successor_crossing_are_ineligible(self):
        event, = self.events
        for key in (SOURCE, SUCCESSOR):
            self.events = [event, event | {'track_id': key, 'source_seconds': 1.9}]
            self.assertEqual(self.review(), {})
        for change in [dict(last_estimate='LV'), dict(detector='car'), dict(epoch='B'),
                       dict(source_seconds=1.61), dict(source_seconds=.5)]:
            self.events = [event | change]
            self.assertEqual(self.review(), {})

    def test_competing_predecessor_or_successor_veto_even_without_votes(self):
        for index in (39, 40, 41, 42, 43):
            frames = self.frames()
            row = frames[index]
            row['objects'].append(sample(NEIGHBOR, row['source_time']['relative_seconds'],
                                         label='car', confirmed=False, dx=.04))
            self.assertEqual(self.review(frames), {})
        frames = self.frames()
        frames.insert(41, frame(1.64, sample(NEIGHBOR, 1.64, confirmed=False)))
        self.assertEqual(self.review(frames), {})
        # Two plausible successors must never be resolved by label quality.
        frames = self.frames()
        for row in frames[41:]:
            row['objects'].append(sample(NEIGHBOR, row['source_time']['relative_seconds'], dx=-.02))
        self.tracks[EPOCH, '40'] = self.successor | {'track_id': NEIGHBOR}
        self.assertEqual(self.review(frames), {})

    def test_discontinuities_direction_size_and_motion(self):
        for gap in (.120001, .52):
            self.assertEqual(self.review(self.frames(gap)), {})
        for mode in ('backwards', 'sideways', 'stationary', 'large', 'small_jump', 'slow'):
            frames = self.frames()
            for n, row in enumerate(frames[41:]):
                t = row['source_time']['relative_seconds']
                if mode == 'backwards':
                    row['objects'][0] = sample(SUCCESSOR, 1.68-n/25)
                if mode == 'sideways':
                    row['objects'][0] = sample(SUCCESSOR, t, dx=n/100)
                if mode == 'stationary':
                    row['objects'][0] = sample(SUCCESSOR, 1.68)
                if mode == 'slow':
                    row['objects'][0] = sample(SUCCESSOR, 1.68+n/100)
                if mode == 'large':
                    row['objects'][0]['box'][2] += .23
                if mode == 'small_jump':
                    row['objects'][0] = sample(SUCCESSOR, t, dx=.035)
            with self.subTest(mode=mode):
                self.assertEqual(self.review(frames), {})

    def test_real_confirmed_observations_in_one_epoch_only(self):
        for index, change in [(38, {'detector_label':'car'}), (42, {'label':'car'}),
                              (43, {'confirmed':False}), (41, {'observed':False})]:
            frames = self.frames(gap=.12)
            frames[index]['objects'][0].update(change)
            self.assertEqual(self.review(frames), {})
        frames = self.frames()
        for row in frames[41:]:
            row['source_time']['epoch'] = 'new'
        self.assertEqual(self.review(frames), {})

    def test_corrupt_observations_are_not_scored(self):
        for mode in ('time', 'session', 'box', 'duplicate'):
            frames = self.frames()
            if mode == 'time':
                frames[40]['source_time']['relative_seconds'] = .8
            if mode == 'session':
                frames[1]['session_id'] = 'other'
            if mode == 'box':
                frames[42]['objects'][0]['box'][3] = float('nan')
            if mode == 'duplicate':
                frames[41]['objects'] *= 2
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.review(frames)
        (self.replay/'summary.json').write_text(json.dumps(dict(observations_sha256='0'*64)))
        with self.assertRaisesRegex(ValueError, 'checksum'):
            self.review()
