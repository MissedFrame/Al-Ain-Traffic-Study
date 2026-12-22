"""CPU-only checks for the recording comparison runner, artifact validation and queue."""
from contextlib import nullcontext
from copy import deepcopy
import csv
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
WORKER = runpy.run_path(str(ROOT/'scripts/recording-coverage-worker.py'))
COMPARE = runpy.run_path(str(ROOT/'scripts/compare-recording-coverage.py'))


def row():
    return dict(source_track_id=1, track_id=str(uuid4()), study_class='UNKNOWN',
                reason='insufficient_independent_views', proposed_class='UNKNOWN',
                method='baseline', timing_group='eligible', observed_frames=5,
                observed_span_us=800000, temporal_rank=0, temporal_leader='',
                fragment_to=None, tentative_would_qualify=False,
                selected_stamps_us=[0,400000], baseline_stamps_us=[0,400000])


class CoverageJobTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name).resolve()
        self.saved = row()
        self.trial = dict(self.saved, proposed_class='LV', method='supplemental_views',
                          selected_stamps_us=[0,400000,800000])
        self.base = dict(source_run=str(uuid4()), input_sha256='a'*64, tracking_sha256='b'*64,
                         detector_sha256='c'*64, tracker='motion_v2', baseline_sha256='d'*64,
                         trajectory_sha256='e'*64, model_sha256='f'*64, first_frames=10,
                         recovery_frames=4, frames=25, total_tracks=2, tracks=1, replaced=0,
                         counts={'UNKNOWN':1}, proposed_counts={'UNKNOWN':1}, suggestions=[])
        self.candidate = dict(self.base, recovery_frames=3, proposed_counts={'LV':1},
                              suggestions=[dict(source_track_id=1, study_class='LV')])

    def write(self, folder, records):
        folder.mkdir(parents=True, exist_ok=True)
        (folder/'tracks.json').write_text(json.dumps(records))

    def test_signature_ignores_timing_but_sees_track_endings_and_all_observation_fields(self):
        signature = WORKER['signature']
        item = dict(frame_id=3, width=640, height=360, tracking=dict(ended_ids=[]),
                    objects=[dict(track_id='test:1', confidence=.9, observed=True, confirmed=True,
                                  box=[0,.2,.4,.6], label='car')])
        self.assertEqual(signature(item),signature(dict(item, inference_fps=31)))
        self.assertNotEqual(signature(item),signature(dict(item, tracking=dict(ended_ids=['test:2']))))
        for change in (dict(label='bus'), dict(track_id='test:3'), dict(confirmed=False), dict(observed=False),
                       dict(confidence=.89), dict(box=[0,.2,.4,.61])):
            self.assertNotEqual(signature(item),signature(dict(item,objects=[dict(item['objects'][0],**change)])))

    def test_source_model_frame_and_trajectory_mismatch_fail_before_class_comparison(self):
        for name in ('source_run','input_sha256','tracking_sha256','detector_sha256','frames','total_tracks',
                     'tracker','baseline_sha256','trajectory_sha256','model_sha256','first_frames'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                COMPARE['reconcile'](self.folder, self.base, {**self.candidate,name:'changed'})
        with self.assertRaises(ValueError):
            COMPARE['reconcile'](self.folder, self.base, dict(self.candidate,recovery_frames=5))

    def test_known_classes_cannot_be_switched_or_withdrawn(self):
        for label in ('MV','UNKNOWN'):
            with self.assertRaises(ValueError):
                COMPARE['verify_rows']([dict(self.trial, study_class='HV', proposed_class=label)],
                    dict(self.candidate, counts={'HV':1}, proposed_counts={label:1},
                         suggestions=[dict(source_track_id=1,study_class=label)]), True)
        for invalid in ([self.trial,self.trial], [], [dict(self.trial,proposed_class='MV')]):
            with self.assertRaises(ValueError):
                COMPARE['verify_rows'](invalid, self.candidate, True)
        with self.assertRaises(ValueError):
            COMPARE['verify_rows']([self.trial], self.candidate, False)
        with self.assertRaises(ValueError):
            COMPARE['verify_rows']([self.trial], dict(self.candidate,suggestions=[]), True)

    def test_reconciliation_fails_on_identity_or_reason_drift(self):
        self.write(self.folder/'production', [self.saved])
        for change in (dict(track_id=str(uuid4())),dict(reason='different')):
            self.write(self.folder/'candidate', [dict(self.trial,**change)])
            with self.assertRaises(ValueError):
                COMPARE['reconcile'](self.folder, self.base, self.candidate)
            self.assertFalse((self.folder/'result.json').exists())
            if (self.folder/'paired-tracks.csv').exists():
                (self.folder/'paired-tracks.csv').unlink()

    def test_diagnostics_are_ranked_bounded_and_do_not_change_suggestions(self):
        rows = [dict(self.saved, source_track_id=k, temporal_rank=5-k, temporal_leader='LV',
                     temporal={'independent_leaders':{'LV':3}}, fragment_to=k+1,
                     fragment={'gap_us':120000}) for k in range(1,5)]
        old = deepcopy(rows)
        preview = WORKER['diagnostic_preview'](rows,limit=2)
        self.assertEqual([r['track'] for r in preview['temporal_preview']], [4,3])
        self.assertEqual(len(preview['fragment_preview']), 2)
        self.assertEqual(preview['fragment_preview'][0]['gap_ms'], 120)
        self.assertEqual(old, rows)

    def test_both_demos_alternate_order_and_publish_only_paired_evidence(self):
        compare = COMPARE['compare']
        available = {k:dict(frames=25, label=k+' s demo') for k in ('90','180')}
        order = []

        def leg(folder, item, progress, *, lookahead):
            self.assertTrue(lookahead)
            order.append((folder.parent.name,folder.name))
            candidate = folder.name == 'candidate'
            self.write(folder, [self.trial if candidate else self.saved])
            for name in ('tracking.json','scoring.json','unpublished.log'):
                (folder/name).write_text('{}')
            progress('testing',.5)
            state = COMPARE['read'](self.folder/'progress.json')
            self.assertLess(state['progress'],100)
            self.assertFalse((self.folder/'result.json').exists())
            return self.candidate if candidate else self.base

        with patch.dict(compare.__globals__, dict(leg=leg, gpu_reservation=lambda root:nullcontext(),
                        sources=lambda root:available, coverage_sources=lambda a:a)):
            compare(self.folder,'both')
        self.assertEqual(order,[('90','production'),('90','candidate'),('180','candidate'),('180','production')])
        report = COMPARE['read'](self.folder/'result.json')
        self.assertTrue(report['coverage_review'] and report['complete'])
        self.assertEqual(len(report['clips']),2)
        self.assertEqual(report['profile_id'],'recording_coverage_v2')
        self.assertFalse(report['serial_reference'])
        with ZipFile(self.folder/'evidence.zip') as archive:
            self.assertEqual(json.loads(archive.read('result.json')),report)
            self.assertFalse(any(p.endswith('.log') for p in archive.namelist()))
            for key in available:
                csv_data = archive.read(f'{key}/paired-tracks.csv').decode('utf-8-sig')
                paired = list(csv.DictReader(csv_data.splitlines()))
                self.assertEqual(len(paired),1)
                self.assertEqual(paired[0]['production_class'],'UNKNOWN')
                self.assertEqual(paired[0]['proposed_class'],'LV')

    def test_serial_reference_affects_only_the_baseline_preprocessor(self):
        compare = COMPARE['compare']
        calls = []
        def leg(folder, item, progress, *, lookahead):
            calls.append((folder.name, lookahead))
            candidate = folder.name == 'candidate'
            self.write(folder, [self.trial if candidate else self.saved])
            for name in ('tracking.json','scoring.json'):
                (folder/name).write_text('{}')
            return self.candidate if candidate else self.base
        with patch.dict(compare.__globals__, dict(leg=leg, gpu_reservation=lambda root:nullcontext(),
                        sources=lambda root:{'90':dict(frames=25, label='Demo')}, coverage_sources=lambda a:a)):
            compare(self.folder,'90',serial_reference=True)
        self.assertEqual(calls,[('production',False),('candidate',True)])
        self.assertTrue(COMPARE['read'](self.folder/'result.json')['serial_reference'])

    def test_reject_invalid_scheduling_before_accessing_any_media(self):
        for mode, scheduling in (('candidate','serial'), ('production','auto'), ('unknown','parallel')):
            with self.assertRaisesRegex(ValueError,'Unexpected comparison'):
                WORKER['main'](str(uuid4()),'90',str(uuid4()),mode,'tracking',scheduling)

    def test_failed_stage_cannot_publish_a_completed_job(self):
        compare = COMPARE['compare']
        with patch.dict(compare.__globals__, dict(gpu_reservation=lambda root:nullcontext(),
                        sources=lambda root:{'90':dict(frames=25, label='Demo')}, coverage_sources=lambda a:a,
                        leg=lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('incomplete')))):
            with self.assertRaises(RuntimeError):
                compare(self.folder, '90')
        self.assertFalse((self.folder/'result.json').exists())
        self.assertFalse((self.folder/'evidence.zip').exists())
