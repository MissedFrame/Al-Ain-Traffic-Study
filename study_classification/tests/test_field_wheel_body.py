"""Pure tests for the offline second pass. No models, devices or network needed."""
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from study_classification.field_vehicle_views import choose, digest, observations
from study_classification.field_wheel_body import classify, decide, wheel_pattern, consistent_pattern, scoring_views


def track(**kwargs):
    return dict(track_id=12, label="car", label_consistent=True, study_class="UNKNOWN",
                reason="no_matched_views", supporting_views=0) | kwargs


def views(body="car", n=5, pattern=None):
    return [dict(body=body, us=i*250_000, score=.91, margin=.85, pattern=pattern,
                 height=85,width=120,cover=0.) for i in range(n)]


class FieldWheelBody(unittest.TestCase):
    def test_only_score_eligible_unresolved_tracks(self):
        result = dict(tracks_detail=[track(), track(track_id=13, study_class="LV"), track(track_id=14)])
        crops = [dict(v, name=f"{k}-{i}", track=k) for k in (12, 13, 14)
                 for i, v in enumerate(views(n=2 if k==14 else 4))]
        crops[0]["cover"] = 0.6
        self.assertEqual(scoring_views(result, crops), {"12-1", "12-2", "12-3"})

    def test_trace_requires_matching_hash_and_unique_integer_ids(self):
        with TemporaryDirectory() as folder:
            trace = Path(folder)/"trace.gz"
            row = [12, 1, .1, .2, .4, .5]
            for rows in ([row], [row, row], [["12", *row[1:]]]):
                trace.write_bytes(gzip.compress(json.dumps([0, rows]).encode()))
                result = {"counter_replay": {"observations_sha256": digest(trace)}}
                if rows == [row]:
                    self.assertEqual(list(observations(result, trace)), [(1, 0, [(12, .1, .2, .4, .5)])])
                else:
                    with self.assertRaisesRegex(ValueError, "Invalid trace"):
                        list(observations(result, trace))
            trace.write_bytes(b"replaced")
            with self.assertRaisesRegex(ValueError, "Wrong observations"):
                list(observations(result, trace))

    def test_mismatched_source_or_session_fails_before_scoring(self):
        with TemporaryDirectory() as folder:
            index = Path(folder)/"views.json"
            index.write_text(json.dumps(dict(session="a", source="b")), encoding="utf8")
            for session, source in (("a", "c"), ("c", "b")):
                result = dict(session_id=session, source_info=dict(sha256=source))
                with self.assertRaisesRegex(ValueError, "Different session or media"):
                    classify(result, folder, None, None)

    def test_views_are_separated_and_bounded(self):
        items = [dict(quality=i, frame=i, us=i*100_000) for i in range(20)]
        self.assertEqual([v["frame"] for v in choose(items)], [11,13,15,17,19])
        with self.assertRaises(ValueError):
            decide(track(), views()+views())

    def test_short_or_tiny_or_covered_views_do_not_vote(self):
        for k, value in (("width",31),("height",15),("cover",.6)):
            self.assertEqual(decide(track(),[v | {k:value} for v in views()])["trial"], "UNKNOWN")
        self.assertEqual(decide(track(),views(n=2))["trial"],"UNKNOWN")
        self.assertEqual(decide(track(),[v|{"us":i*200_000} for i,v in enumerate(views(n=3))])["trial"],"UNKNOWN")

    def test_pair_only_matters_for_a_visible_side(self):
        v=views()[0]
        angle={"side":.77,"roof":.05}
        detections=[[.16,.75,.13,.2,.8],[.68,.79,.12,.21,.9]]
        self.assertEqual(wheel_pattern(v,detections,angle,False)[0], 2)
        self.assertIsNone(wheel_pattern(v,detections,angle,True))
        self.assertIsNone(wheel_pattern(v,detections,{"side":.05,"roof":.1},False))
        self.assertIsNone(wheel_pattern(v,detections[:1],angle,False))
        self.assertIsNone(wheel_pattern(v,detections[:1]*2,angle,False))
        self.assertIsNone(wheel_pattern(v,detections,angle|{"roof":.9},False))

    def test_wheel_support_requires_repeat_and_similar_spacing(self):
        pair=(2,.52,.18)
        v=views("van",pattern=pair)
        self.assertEqual(consistent_pattern(v),2)
        self.assertEqual(consistent_pattern([v[0],v[1]|{"pattern":(2,.24,.18)}]),0)
        self.assertEqual(decide(track(),v)["trial"],"MV")
        self.assertEqual(decide(track(),views("van"))["trial"],"UNKNOWN")
        self.assertEqual(decide(track(),views(pattern=(3,.5,.14)))["reason"],"wheel_conflict")

    def test_protected_classes_and_unmapped_bodies(self):
        for body in ("three_wheeler","pickup","other"):
            self.assertEqual(decide(track(),views(body))["trial"],"UNKNOWN")
        self.assertEqual(decide(track(reason="unmapped_vehicle_type"),views())["trial"],"UNKNOWN")
        self.assertEqual(decide(track(study_class="HV"),views())["trial"],"HV")
        self.assertEqual(decide(track(),views())["trial"],"LV")
        bad=views()
        bad[-1]["body"]="bus"
        self.assertEqual(decide(track(),bad)["trial"],"UNKNOWN")

    def test_motorcycle_corroboration_requires_uvh_and_sustained_body(self):
        t=track(reason="motorcycle_family_conflict",supporting_views=4)
        self.assertEqual(decide(t,views("motorcycle"))["trial"],"MC")
        for change in (dict(label="motorcycle"),dict(supporting_views=1),dict(label_consistent=False)):
            self.assertEqual(decide(t|change,views("motorcycle"))["trial"],"UNKNOWN")
        self.assertEqual(decide(t,views())["trial"],"UNKNOWN")
