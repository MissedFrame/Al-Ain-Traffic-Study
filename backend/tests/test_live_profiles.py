import csv
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from types import SimpleNamespace

from traffic_api.analysis import AnalysisSupervisor
from traffic_api.live_profile import host_profile, resolve_profile, worker_environment, ROOT
from traffic_api.live_review_priority import attach_review, prioritize, read_evidence
from traffic_api.live_uvh_export import _event_files
from traffic_api.live_uvh_preview import LivePreview
from vision.live_uvh_review import POLICY


class ProfileTests(unittest.TestCase):
    def test_production_unchanged(self):
        value = host_profile(SimpleNamespace(analysis_weights='existing', analysis_cpu_threads=4,
                                             analysis_cpu_core_type='any'))
        self.assertEqual((value.weights, value.threads, value.input_height, value.review), ('existing',4,None,False))
        self.assertNotIn('TRAFFIC_UVH_REVIEW_PATH', worker_environment())
        with self.assertRaises(ValueError):
            resolve_profile('bad',None,0,'any')

    def test_optimized_settings(self):
        for name in ('performance','rectangular'):
            live = resolve_profile(name, 'original', 6, 'any')
            self.assertEqual((live.threads,live.core_type,live.review),(5,'performance',True))
            self.assertEqual(live.input_height,384 if name=='rectangular' else None)
        self.assertEqual(resolve_profile('review', 'original', 6, 'any').threads,6)

    def test_rectangle_worker_shape_and_guard(self):
        args = ('python','worker','weights','source','log',lambda: False)
        with self.assertRaises(ValueError):
            AnalysisSupervisor(*args, input_height=384)
        with self.assertRaises(ValueError):
            AnalysisSupervisor(*args, input_height=384, requested_engine='openvino', inference_requests=3)
        x = AnalysisSupervisor(*args, input_height=384, requested_engine='openvino')
        self.assertEqual(x.snapshot()['input_height'],384)
        self.assertIsNone(x._validate_runtime({'session_id':'s'},'s'))

    def test_profile_hash_rejects_wrong_shape(self):
        preview = LivePreview()
        old = preview.tracking()['sha256']
        preview.input_height = 384
        self.assertNotEqual(old,preview.tracking()['sha256'])
        self.assertFalse(preview.bind_profile(None))
        body = dict(input_size=640,policy_id='live_motion_v1',tracker={})
        for height in (None,384):
            if height:
                body['input_height']=height
            digest = hashlib.sha256(json.dumps(body,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            self.assertEqual(preview.bind_profile(dict(body, policy_sha256=digest)), bool(height))


class PriorityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/'uvh-review.ndjson'
        self.row = dict(schema_version=1,review_only=True,session_id='s',track_id='s:1',
                        epoch='e',review_policy=POLICY,policy_sha256='p',min_confidence=.65,
                        min_margin=.2,recovered_matches=3,candidate_supporting_views=3,
                        candidate_support_span_us=500_000, candidate_independent_views=4,
                        frame_id=50,study_class='UNKNOWN',reason='no_matched_views',
                        recovery_class='MV',candidate_class='MV',candidate_reason='consistent_track_votes',
                        candidate_score=.88)

    def test_bad_evidence_fails_closed(self):
        for change in [dict(epoch=None),dict(session_id='t'),dict(review_only=False),
                       dict(reason='car_to_heavy_vehicle'),dict(study_class='HV'),dict(min_margin=.1),
                       dict(candidate_score=float('nan')),dict(candidate_supporting_views=2),
                       dict(candidate_support_span_us=499_999),dict(candidate_independent_views=5),
                       dict(recovered_matches=0),dict(candidate_class='LV'),dict(policy_sha256='q')]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.path.write_text(json.dumps(dict(self.row,**change)))
                read_evidence(self.path,'s','p')

    def test_duplicates_and_checksums(self):
        self.path.write_text((json.dumps(self.row)+'\n')*2)
        with self.assertRaises(ValueError):
            read_evidence(self.path,'s','p')
        self.path.write_text(json.dumps(self.row))
        with self.assertRaises(ValueError):
            read_evidence(self.path,'s','p',expected_hash='wrong')

    def test_export_keeps_original_and_marks_recovery(self):
        self.path.write_text(json.dumps(self.row))
        snapshot = dict(session_id='s',camera_id='c',context={'policy_sha256':'p'},as_of='now',
                        complete=True,votes=[dict(epoch='e',frame_id=10,source_track_id=1,
                        study_class='UNKNOWN',reason='no_matched_views')],
                        events=[dict(source_track_id=1,study_class='UNKNOWN')])
        attach_review(snapshot,self.path)
        self.assertEqual(_event_files(self.path.parent,snapshot,'h'),1)
        with (self.path.parent/'review_queue.csv').open(encoding='utf-8-sig') as stream:
            event = next(csv.DictReader(stream))
        self.assertEqual((event['study_class'],event['recovery_class'],event['review_priority']),
                         ('UNKNOWN','MV','2'))
        self.assertEqual(event['field_accepted'],'False')
        snapshot['votes'][0]['epoch']='other'
        with self.assertRaises(ValueError):
            attach_review(snapshot,self.path)

    def test_disagreement_is_priority_even_with_label(self):
        for fields in [dict(observed_label='bus',detector_label_at_confirmation='car'),
                       dict(sampled_detector_disagreements=1),dict(candidate_class='MV')]:
            flags=[]
            self.assertEqual(prioritize(dict(study_class='LV',**fields),flags),1)
            self.assertEqual(len(flags),1)
        self.assertIsNone(prioritize(dict(study_class='LV'),[]))

    def test_pairing_does_not_assign_ambiguous_crossings(self):
        match=runpy.run_path(str(ROOT/'scripts/compare-live-profiles.py'))['match_events']
        row={'direction':'left','source_seconds':1,'x':.5}
        self.assertEqual(list(match([row],[row])),[(row,row)])
        self.assertEqual(len(list(match([row,row],[row]))),3)
        self.assertEqual(len(list(match([row],[dict(row,direction='right')]))),2)
