"""The opt-in review sidecar cannot change official classifications."""
from dataclasses import replace
from io import StringIO
import json
import os
import unittest
from unittest.mock import patch

from vision.evidence_votes import EvidenceVotes, REVIEW_ID
from vision.live_uvh import _Votes, LiveUVH, MAX_VIEWS
from vision.test_live_uvh import BOX, SID, TRUCK, SEDAN, frame

LCV = 'LCV', .76, BOX


class EvidenceTests(unittest.TestCase):
    def compare(self, samples):
        stream = StringIO()
        reviewer = EvidenceVotes(SID, stream, hz=10)
        ordinary = _Votes(SID)
        for s, detections in samples:
            self.assertEqual(reviewer.score(s, detections), ordinary.score(s, detections))
        self.assertEqual(reviewer.expire(), ordinary.expire())
        self.assertFalse(reviewer.histories)
        return json.loads(stream.getvalue())

    def test_strong_truck_is_an_opinion_only(self):
        seq = [(frame(i*3, label='truck'), [d]) for i,d in enumerate([LCV]*3+[TRUCK]*3)]
        row = self.compare(seq)
        self.assertEqual(row['evidence_profile'],REVIEW_ID)
        self.assertEqual((row['study_class'],row['candidate_class']),('UNKNOWN','HV'))
        self.assertEqual(row['method'],'truck_consensus')
        self.assertEqual(row['votes'],{'MV':3,'HV':3})
        self.assertEqual(row['candidate_support_span_us'],600000)
        self.assertEqual(len(row['audit']['witnesses']),3)
        self.assertIsNone(row['recovery_class'])
        changed = [(replace(s,non_heavy=frozenset([1])) if i==1 else s,d)
                   for i,(s,d) in enumerate(seq)]
        self.assertEqual(self.compare(changed)['candidate_class'],'UNKNOWN')

    def test_known_decisions_and_family_veto(self):
        for detection,expected in [(TRUCK,'UNKNOWN'),(SEDAN,'LV')]:
            row = self.compare([(frame(i*3),[detection]) for i in range(5)])
            self.assertEqual(row['study_class'],expected)
            self.assertEqual(row['candidate_class'],expected)
            self.assertEqual(row['method'],'baseline')

    def test_epoch_reset_and_truncated_history_cannot_recover(self):
        old = [(frame(1,epoch='before',label='truck'),[TRUCK])]
        seq = [(frame(i*3,label='truck'),[TRUCK if i%2 else LCV]) for i in range(2*MAX_VIEWS+2)]
        row = self.compare(old+seq)
        self.assertTrue(row['truncated'])
        self.assertEqual(row['epoch'],'source')
        self.assertEqual(row['candidate_class'],'UNKNOWN')
        self.assertFalse(row['audit'])

    def test_simulator_only_no_raw_query_or_other_experiments(self):
        env = {'TRAFFIC_UVH_REVIEW_PATH':'some-file', 'TRAFFIC_EVIDENCE_REVIEW':'1'}
        with patch.dict(os.environ,env,clear=True), patch('vision.live_uvh._Cuda') as cuda:
            worker = LiveUVH('.',SID,lambda _:None)
            self.assertFalse(worker._evidence_review)
            self.assertTrue(cuda.call_args.kwargs['review'])
            worker = LiveUVH('.',SID,lambda _:None,simulate_live=True)
            self.assertTrue(worker._evidence_review)
            self.assertFalse(cuda.call_args.kwargs['review'])
            for flag in ['TRAFFIC_COMPARE_UVH','TRAFFIC_UVH_LEGACY_MATCHING']:
                with patch.dict(os.environ,{flag:'1'}), self.assertRaises(ValueError):
                    LiveUVH('.',SID,lambda _:None,simulate_live=True)
