import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from study_classification.field_vehicle_views import adaptive_views, digest, observations
from study_classification.field_track_links import (
    discontinuous, motion_match, support_window, unambiguous,
)
from study_classification.field_wheels import merge_tires
from study_classification.field_recovery import decide
from study_classification.field_distant import match


def track(**kwargs):
    return dict(track_id=1, first_frame=3, last_frame=40, observed_frames=38,
                supporting_views=2, label="car", label_consistent=True,
                reason="insufficient_independent_views") | kwargs


def evidence():
    return [dict(us=n*125_000, frame=n+1, early=n<2, body="car", width=120, height=80,
                 score=.9, margin=.8, cover=.1, pattern=None) for n in range(4)]


def prior(**kwargs):
    return dict(track=1, trial="UNKNOWN", before="UNKNOWN", body=None, views=[],
                reason="insufficient_quality_or_duration") | kwargs


class TestRecovery(unittest.TestCase):
    def test_real_lead_in_only_for_a_confirmed_id(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/"input.gz"
            frames = [[n*40_000, [[1,int(n>=2),.1,.2,.3,.4],[99,0,.3,.1,.5,.2]]] for n in range(4)]
            path.write_bytes(gzip.compress("\n".join(map(json.dumps,frames)).encode()))
            result = dict(tracks_detail=[track()], counter_replay=dict(observations_sha256=digest(path)))
            self.assertEqual([len(row) for _,_,row in observations(result,path)], [0,0,1,1])
            augmented = list(observations(result,path,recover=True))
            self.assertEqual([[b[0] for b in row] for _,_,row in augmented], [[1]]*4)

    def test_adaptive_selection_preserves_time_and_does_not_duplicate(self):
        items = [dict(frame=i, us=i*33_333, quality=1) for i in range(6)]
        rows = adaptive_views(items)
        self.assertGreaterEqual(len(rows), 3)
        self.assertLessEqual(len(rows), 4)
        self.assertGreaterEqual(rows[-1]["us"]-rows[0]["us"],120_000)
        self.assertTrue(all(b["us"]-a["us"] >= 30_000 for a,b in zip(rows,rows[1:])))
        self.assertEqual(adaptive_views(items[:1]), [])
        with self.assertRaises(ValueError):
            decide(track(), prior(), evidence()[:1]*3, overhead=False)

    def test_protected_decisions_and_abstentions(self):
        self.assertEqual(decide(track(),prior(trial="HV"),[],overhead=False)["trial"],"HV")
        for reason in ("car_to_heavy_vehicle","unmapped_vehicle_type","supplemental_conflict"):
            self.assertEqual(decide(track(reason=reason),prior(),evidence(),overhead=False)["trial"],"UNKNOWN")
        self.assertEqual(decide(track(),prior(),evidence(),overhead=False,unstable=True)["trial"],"UNKNOWN")
        self.assertEqual(decide(track(),prior(),evidence()[:2],overhead=False)["trial"],"UNKNOWN")
        self.assertEqual(decide(track(),prior(),evidence(),overhead=False)["trial"],"LV")
        three = [v | {"body":"three_wheeler"} for v in evidence()]
        out = decide(track(),prior(),three,overhead=False)
        self.assertEqual((out["body"],out["trial"]),("three_wheeler","UNKNOWN"))

    def test_wheels_never_double_vote_across_scales(self):
        pair = [[.2,.7,.2,.2,.9],[.7,.7,.2,.2,.85]]
        self.assertEqual(merge_tires(pair, pair), pair)
        rows = [v | {"pattern": (2,.5,.2)} for v in evidence()]
        self.assertEqual(decide(track(),prior(),rows,overhead=False)["reason"],"multiscale_wheels_and_body")
        self.assertEqual(decide(track(),prior(),rows,overhead=True)["trial"],"UNKNOWN")
        for row in rows:
            row["pattern"] = (3,.5,.2)
        self.assertEqual(decide(track(),prior(),rows,overhead=False)["trial"],"UNKNOWN")

    def test_small_vehicle_requires_unambiguous_localized_detections(self):
        car = SimpleNamespace(x=3,y=4,w=27,h=42,category="car",conf=.85)
        box = (3,4,30,46)
        self.assertIsNone(match(box,[car,car]))
        self.assertIsNone(match((50,50,65,80),[car]))
        zoom = match(box,[car])
        rows = [v | dict(width=27,height=42,zoom=zoom,aerial="car",aerial_score=.9) for v in evidence()]
        self.assertEqual(decide(track(),prior(),rows,overhead=True)["trial"],"LV")
        rows[1]["zoom"] = zoom | {"category":"van"}
        self.assertEqual(decide(track(),prior(),rows,overhead=True)["trial"],"UNKNOWN")

    def test_links_need_unique_motion_and_support(self):
        a = (0,.1,.2,.1,.2,1e-7,0.)
        b = (200_000,.12,.2,.1,.2,1e-7,0.)
        self.assertTrue(motion_match(a,b))
        self.assertFalse(motion_match(b,a))
        self.assertFalse(motion_match(a,(200_000,.6,.2,.1,.2,1e-7,0.)))
        self.assertEqual(unambiguous([(1,2),(3,2),(4,5),(4,6),(7,8)]), [(7,8)])
        link = dict(label="LV",other=22,original=True)
        rows = evidence()[2:]
        self.assertEqual(decide(track(),prior(),rows,overhead=False,linked=link)["trial"], "LV")
        self.assertEqual(decide(track(),prior(),rows,overhead=False,linked=link|{"label":"HV"})["trial"], "UNKNOWN")

    def test_jumps_between_evidence_and_event_block_recovery(self):
        points = [(0,.2,.2,.1,.1),(100_000,.21,.2,.1,.1),(200_000,.8,.1,.1,.1)]
        self.assertTrue(discontinuous(support_window(points, [0,150_000])))
        self.assertFalse(discontinuous(support_window(points, [0,100_000])))
        self.assertTrue(discontinuous([points[0],(410_000,.2,.2,.1,.1)]))
