"""Only generated media and labels are used. No traffic quality claims."""
import csv
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from dataset_tools.validation import file_sha256
from study_classification.comparison_training import comparison_training
from training_tools.calibration import fit_calibration, local_opinion, partition_calibration
from training_tools.gates import prepare_training
from training_tools.local_review import main as review, score_views
from training_tools.review import REVIEW_COLUMNS, reviewed_training_rows, select_views
from training_tools.tests.fixtures import make_video_fixture


class CalibrationTests(unittest.TestCase):
    def test_reserve_sessions_and_reject_group_leakage(self):
        def rows(prefix):
            return [dict(capture_session_id=prefix, study_class=c, physical_vehicle_group_id=prefix + c,
                         media_asset_id=prefix + c) for c in ('LV', 'MV', 'HV', 'MC')]
        train, tune, held = rows('a'), rows('b'), rows('c')
        self.assertEqual(partition_calibration(train, tune + held, ['c'], .1), (tune, held))
        for sessions, error in ((None, .1), (['c'], None), (['z'], .1), (['c', 'c'], .1),
                                (['b', 'c'], .1), (['c'], float('nan'))):
            with self.subTest(sessions=sessions), self.assertRaises(ValueError):
                partition_calibration(train, tune + held, sessions, error)
        held[0]['physical_vehicle_group_id'] = train[0]['physical_vehicle_group_id']
        with self.assertRaisesRegex(ValueError, 'overlap'):
            partition_calibration(train, tune + held, ['c'], .1)

    def test_pool_first_abstain_on_tie_and_never_emit_a_primary_label(self):
        scores = [[.7 if c == i else .1 for c in range(4)] for i in range(4)]
        fit = fit_calibration(scores * 2, [0, 1, 2, 3] * 2, list('abcd') * 2, 0)
        self.assertFalse(fit['accept_none'])
        self.assertLess(fit['temperature'], 1.)
        self.assertEqual(fit['fit_metrics']['groups'], 4)
        self.assertEqual(local_opinion(scores[:2], fit)['opinion'], 'UNKNOWN')
        tied = fit_calibration([*scores, [.25] * 4], [0, 1, 2, 3, 0], list('abcde'), 0)
        self.assertEqual(tied['fit_metrics']['coverage'], .8)
        decision = local_opinion([scores[3], scores[3], scores[1]], fit)
        self.assertEqual(decision['opinion'], 'MC')
        self.assertTrue(decision['review_only'])
        failed = fit_calibration(scores, [1, 2, 3, 0], list('abcd'), 0)
        self.assertTrue(failed['accept_none'])
        self.assertEqual(local_opinion([scores[3]], failed)['opinion'], 'UNKNOWN')
        for bad in ([], scores, [[1, 0, 0, float('nan')]], [[.3, .1, 0, 0]]):
            with self.assertRaises(ValueError):
                local_opinion(bad, fit)


def replay_fixture(folder, clip):
    folder.mkdir()
    session = str(uuid4())
    trace = folder / 'observations.ndjson'
    events = folder / 'events.json'
    track = session + ':1'
    events.write_text(json.dumps([dict(track_id=track, last_estimate='UNKNOWN')]))
    with trace.open('w') as out:
        for i in range(4):
            print(json.dumps(dict(type='frame', session_id=session, frame_id=i + 1,
                width=96, height=64, source_time=dict(epoch='test', relative_seconds=i / 10),
                objects=[dict(confirmed=True, observed=True, track_id=track,
                              box=[4/96, 4/64, 92/96, 60/64])])), file=out)
    summary = dict(session=session, final_state='stopped', source_frames=4, source_sha256=file_sha256(clip),
                   mode='gpu', test_only=True, limited=False, metrics={'errors': 0},
                   final_event_classes={'UNKNOWN': 1}, processed=4, replaced=0,
                   events_sha256=file_sha256(events), observations_sha256=file_sha256(trace))
    (folder / 'summary.json').write_text(json.dumps(summary))
    queue = folder / 'queue.csv'
    queue.write_text(f'session_id,source_track_id\n{session},1\n')
    return queue


class LocalReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / 'dataset'
        make_video_fixture(self.root, calibration_sessions=True)
        self.plan = prepare_training(self.root)
        self.assertTrue(self.plan['valid'], self.plan['errors'])

    def test_bind_views_and_fail_closed_on_mismatch(self):
        clip = self.root / 'media/synthetic-001.avi'
        replay = self.base / 'replay'
        queue = replay_fixture(replay, clip)
        _, ids, views = select_views(replay, clip, queue)
        self.assertEqual(ids, {1})
        self.assertEqual([v['frame_index'] for v in views], [1, 3])
        with self.assertRaisesRegex(ValueError, 'hashes'):
            select_views(replay, self.root / 'media/synthetic-002.avi', queue)
        queue.write_text(f'session_id,source_track_id\n{uuid4()},1\n')
        with self.assertRaisesRegex(ValueError, 'different session'):
            select_views(replay, clip, queue)
        with (replay / 'events.json').open('a') as stream:
            stream.write(' ')
        with self.assertRaisesRegex(ValueError, 'hashes'):
            select_views(replay, clip)

    def test_review_selection_cannot_inject_labels_or_final_test_crops(self):
        path = self.base / 'review.csv'
        for key, bad in (('review_class', 'HV'), ('human_label_status', 'predicted'),
                         ('source_sha256', 'abc'), ('frame_index', 2), ('left', 81)):
            with path.open('w', newline='') as out:
                writer = csv.DictWriter(out, fieldnames=REVIEW_COLUMNS)
                writer.writeheader()
                for i, row in enumerate(self.plan['rows_train']):
                    item = dict(physical_vehicle_group_id=row['physical_vehicle_group_id'],
                                review_class=row['study_class'], human_label_status='reviewed',
                                source_sha256=row['media_sha256'], frame_index=row['frame_id'],
                                left=4, top=4, right=92, bottom=60)
                    if i == 0:
                        item[key] = bad
                    writer.writerow(item)
            with self.subTest(key=key), self.assertRaises(ValueError):
                reviewed_training_rows(self.plan, [path])

    def test_review_to_training_to_calibrated_selective_opinions(self):
        import cv2
        import numpy as np
        from training_tools.cli import main as train
        from training_tools.gates import PROJECT_ROOT
        settings = json.loads((PROJECT_ROOT / 'config/training/default-training.json').read_text())
        settings['training'].update(threads=1, input_size=64, epochs=1, max_steps=1, batch_size=4)
        config = self.base / 'settings.json'
        config.write_text(json.dumps(settings))
        args = ['--root', str(self.root), '--run-id', 'synthetic', '--settings', str(config),
                '--max-accepted-error', '.1', '--json']
        for i in range(13, 17):
            args += ['--calibration-session', f'synthetic-session-{i:03d}']
        for i, code in enumerate(('LV', 'MV', 'HV', 'MC'), 1):
            clip = self.root / f'media/synthetic-{i:03d}.avi'
            replay = self.base / f'replay-{i}'
            queue = replay_fixture(replay, clip)
            output = self.base / f'pack-{i}'
            with redirect_stdout(io.StringIO()):
                self.assertEqual(review(['--replay', str(replay), '--clip', str(clip),
                                         '--queue', str(queue), '--output', str(output)]), 0)
            worksheet = output / 'blind_review.csv'
            with worksheet.open() as stream:
                rows = list(csv.DictReader(stream))
            self.assertFalse(any(row['review_class'] for row in rows))
            rows[-1].update(physical_vehicle_group_id=f'synthetic-vehicle-{i:03d}',
                            review_class=code, human_label_status='reviewed')
            with worksheet.open('w', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=REVIEW_COLUMNS)
                writer.writeheader()
                writer.writerows(rows)
            args += ['--reviewed-crops', str(worksheet)]
        with patch('training_tools.cli.live_activity', return_value={'busy': False}), redirect_stdout(io.StringIO()) as captured:
            status = train('train', args)
        self.assertEqual(status, 0, captured.getvalue())
        report = json.loads(captured.getvalue())
        self.assertFalse(report['final_test_pixels_accessed'])
        self.assertEqual(report['training']['validation_metrics']['groups'], 4)
        self.assertEqual(report['training']['provenance']['selected_training_groups'], 4)
        run = self.root / 'runs/synthetic'
        _, _, views = select_views(replay, clip)
        with self.assertRaisesRegex(ValueError, 'frozen dataset'):
            score_views(clip, views, run)
        clip = self.base / 'new.avi'
        video = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*'MJPG'), 10, (96, 64))
        try:
            for i in range(4):
                video.write(np.full((64, 96, 3), 120 + i, dtype=np.uint8))
        finally:
            video.release()
        replay = self.base / 'new'
        queue = replay_fixture(replay, clip)
        output = self.base / 'scored'
        with redirect_stdout(io.StringIO()):
            self.assertEqual(review(['--replay', str(replay), '--clip', str(clip), '--queue', str(queue),
                                     '--output', str(output), '--run', str(run)]), 0)
        with (output / 'local_opinions.csv').open() as stream:
            row, = csv.DictReader(stream)
        self.assertEqual(row['review_only'], 'True')
        self.assertEqual(row['views'], '2')
        comparison = self.base / 'comparison'
        result = comparison_training(replay, clip, comparison, run=run)
        self.assertEqual(result['status'], 'scored', result)
        self.assertEqual(result['tracks_scored'], 1)
        self.assertEqual(result['accepted_opinions'], int(row['opinion'] != 'UNKNOWN'))
        with (comparison / result['opinions']).open() as stream:
            self.assertEqual(list(csv.DictReader(stream)), [row])
        (run / 'calibration.json').write_text('{}')
        _, _, views = select_views(replay, clip)
        with self.assertRaisesRegex(ValueError, 'artifact changed'):
            score_views(clip, views, run)
