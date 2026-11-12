"""Speed population identity uses actual crossings, never caller crop extents."""
from copy import deepcopy
from datetime import datetime,timedelta,timezone
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from traffic_api.study_speed import compute_speed

T = datetime(2026,11,10,tzinfo=timezone.utc)


class SpeedIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root/'source.jsonl').write_bytes(b'synthetic source anchor; points are supplied separately')
        self.cal = {'id':'cal1','version':1,'distance_m':10,
            'gate_a':{'start':[0.2,0],'end':[0.2,1]},
            'gate_b':{'start':[0.8,0],'end':[0.8,1]},
            'approved_by':None,'approved_at':None,'reference_ref':None}

    def sample(self, identity, observations, **changes):
        return {'id':identity,'calibration_id':'cal1','session_id':'source-session',
            'source_track_id':1,'source_ref':'source.jsonl',
            'observations':[{'at':(T+timedelta(seconds=seconds)).isoformat(),'x':x,'y':0.5}
                for seconds,x in observations],**changes}

    def evaluate(self, samples, cal=None):
        return compute_speed({'calibrations':[cal or self.cal],'speed_samples':samples},self.root)

    def test_overlapping_windows_with_same_interpolated_crossings_all_excluded(self):
        one = self.sample('wide',[(0,0),(10,1)])
        two = self.sample('narrow',[(1,0.1),(9,0.9)])
        result = self.evaluate([one,two])
        self.assertEqual(result['n'],0)
        self.assertEqual(len(result['excluded']),2)
        self.assertIsNone(result['mean_kmh']);self.assertIsNone(result['p85_kmh'])
        self.assertTrue(all('measurement_identity' in row['reason'] for row in result['excluded']))

    def test_extra_before_after_points_cannot_doubleweight_same_passage(self):
        one = self.sample('base',[(0,0),(10,1)])
        two = self.sample('extended',[(-1,0),(0,0),(10,1),(11,1)])
        self.assertEqual(self.evaluate([one,two])['n'],0)

    def test_later_reverse_passage_with_distinct_crossings_is_retained(self):
        one = self.sample('outward',[(0,0),(10,1)])
        back = self.sample('return',[(20,1),(40,0)])
        result = self.evaluate([one,back])
        self.assertEqual(result['n'],2)
        self.assertAlmostEqual(result['mean_kmh'],4.5)
        self.assertAlmostEqual(result['p85_kmh'],5.55)
        self.assertEqual([row['direction'] for row in result['samples']],['a_to_b','b_to_a'])
        self.assertNotEqual(result['samples'][0]['measurement_identity'],result['samples'][1]['measurement_identity'])
        self.assertFalse(result['field_accepted'])

    def test_duplicate_outward_excluded_but_later_return_not_removed(self):
        samples=[self.sample('wide',[(0,0),(10,1)]),
                 self.sample('narrow',[(1,0.1),(9,0.9)]),
                 self.sample('return',[(20,1),(40,0)])]
        result=self.evaluate(samples)
        self.assertEqual(result['n'],1);self.assertAlmostEqual(result['mean_kmh'],3)
        self.assertEqual(result['samples'][0]['id'],'return')

    def test_identical_bytes_at_alias_path_do_not_create_new_measurement(self):
        (self.root/'alias.jsonl').write_bytes((self.root/'source.jsonl').read_bytes())
        one=self.sample('one',[(0,0),(10,1)])
        alias=self.sample('alias',[(1,0.1),(9,0.9)],source_ref='alias.jsonl')
        self.assertEqual(self.evaluate([one,alias])['n'],0)

    def test_source_sha256_binds_current_bytes_and_optional_expected_hash(self):
        sample=self.sample('one',[(0,0),(10,1)])
        expected=hashlib.sha256((self.root/'source.jsonl').read_bytes()).hexdigest()
        result=self.evaluate([{**sample,'source_sha256':expected}])
        row=result['samples'][0]
        self.assertEqual(row['source_sha256'],expected)
        self.assertEqual(row['measurement_identity']['source_sha256'],expected)
        self.assertEqual(row['measurement_identity']['calibration_version'],1)
        self.assertEqual(row['source_binding'],'expected_hash_matched')
        self.assertFalse(row['source_points_extracted_from_evidence_verified'])
        (self.root/'source.jsonl').write_bytes(b'tampered current source')
        mismatch=self.evaluate([{**sample,'source_sha256':expected}])
        self.assertEqual(mismatch['n'],0)
        self.assertIn('SHA256',mismatch['excluded'][0]['reason'])
        current=self.evaluate([sample])
        self.assertNotEqual(current['samples'][0]['source_sha256'],expected)
        self.assertEqual(current['samples'][0]['source_binding'],'current_bytes_hashed_only')
        self.assertFalse(current['field_accepted'])

    def test_missing_or_invalid_expected_source_hash_excluded(self):
        for changes in ({'source_ref':'missing.jsonl'},{'source_sha256':'not-a-digest'},
                        {'source_sha256':'f'*64},{'source_sha256':True}):
            result=self.evaluate([self.sample('one',[(0,0),(10,1)],**changes)])
            self.assertEqual(result['n'],0);self.assertEqual(len(result['excluded']),1)

    def test_reference_file_hash_is_provenance_without_implying_calibration_approval(self):
        (self.root/'distance.txt').write_bytes(b'synthetic calibration note; not independently verified')
        cal={**self.cal,'reference_ref':'distance.txt'}
        row=self.evaluate([self.sample('one',[(0,0),(10,1)])],cal)['samples'][0]
        self.assertEqual(row['calibration_reference']['state'],'file_hashed')
        self.assertEqual(row['calibration_reference']['sha256'],hashlib.sha256((self.root/'distance.txt').read_bytes()).hexdigest())
        self.assertFalse(row['calibration_reference']['independently_verified'])
        missing=self.evaluate([self.sample('one',[(0,0),(10,1)])],{**cal,'reference_ref':'missing.txt'})
        self.assertEqual(missing['samples'][0]['calibration_reference']['state'],'unavailable')
        self.assertFalse(missing['field_accepted'])

    def test_changed_file_during_hash_is_excluded_without_speed_statistic(self):
        def changing(path):
            digest=hashlib.sha256(path.read_bytes()).hexdigest()
            path.write_bytes(b'changed during source inspection')
            return digest
        with patch('traffic_api.study_speed.digest_file',side_effect=changing):
            result=self.evaluate([self.sample('one',[(0,0),(10,1)])])
        self.assertEqual(result['n'],0)
        self.assertIn('changed during',result['excluded'][0]['reason'])

    def test_one_window_containing_both_passages_remains_ambiguous(self):
        result=self.evaluate([self.sample('both',[(0,0),(10,1),(20,1),(40,0)])])
        self.assertEqual(result['n'],0)
        self.assertIn('Exactly one',result['excluded'][0]['reason'])


if __name__=='__main__':unittest.main()
