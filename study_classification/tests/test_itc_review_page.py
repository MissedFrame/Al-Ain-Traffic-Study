"""Portable review pages must keep local evidence safe and sample scopes explicit."""

import json
import unittest

from study_classification.itc_review_page import render


def track(path="crops/cam01/cam01-001-000053.jpg"):
    view = dict(path=path, frame=53, elapsed_us=1000000, width_px=184, height_px=130, extra="omit")
    return dict(id="cam01-001", camera="cam01", track_id=1, frames=30, crossings=1, crossed=True,
                prediction="UNKNOWN", itc_auto="UNKNOWN", candidate="VAN", body="VAN", axle_count=None,
                reason="gross_weight_required", manual_review=True, flags=["position_jump"],
                visual="VAN_LIKE", notes="Panel van", cohort="crossing", valid_reference=False,
                commercial_choice="VAN", views=[view], private="omit")


def summary(classes=()):
    return dict(tracks=1, frames=80, crossing_tracks=1, events=1, per_class=list(classes))


class TrackReviewPage(unittest.TestCase):
    def test_no_reference_or_tracks(self):
        html = render([], dict(tracks=0, frames=0, crossing_tracks=0, events=0, per_class=[]))
        self.assertIn("Provisional AI review", html)
        self.assertIn("No human ground truth", html)
        self.assertIn("AI visual agreement only", html)
        self.assertIn("gross weight", html)
        self.assertIn("No eligible reference", html)
        self.assertNotIn("<table>", html)
        self.assertNotIn("0.0%", html)

    def test_all_video_sample_includes_unassigned_and_zero_denominators(self):
        classes = [
            dict(code="CAR", reference=4, correct=2, unassigned=1, wrong=1,
                 called=2, recall=.5, precision=1.0),
            dict(code="BUS", reference=0, correct=0, unassigned=0, wrong=0,
                 called=1, recall=None, precision=0.0),
            dict(code="MC", reference=1, correct=0, unassigned=1, wrong=0,
                 called=0, recall=0.0, precision=None),
        ]
        html = render([track()], summary(classes) | {"sampled": 9})
        self.assertIn("5 scored tracks from 9 blind reviews", html)
        self.assertIn("No eligible samples for BUS", html)
        self.assertIn("75.0%</td><td><b>50.0%", html)
        self.assertIn("2</td><td>100.0%", html)
        self.assertIn("<b>—</b></td><td>1</td><td>0.0%", html)
        self.assertIn("<b>0.0%</b></td><td>0</td><td>—", html)

    def test_metadata_is_text_and_unneeded_fields_omitted(self):
        row = track()
        row["notes"] = '</script><script>alert("x")</script> & test'
        html = render([row], summary())
        self.assertNotIn("omit", html)
        self.assertNotIn(row["notes"], html)
        self.assertNotIn("innerHTML", html)
        data = html.split('id="data">')[1].split("</script>")[0]
        stored, = json.loads(data)
        self.assertEqual(stored["notes"], row["notes"])
        self.assertEqual(stored["flags"], ["position_jump"])
        self.assertEqual(stored["views"][0]["path"], row["views"][0]["path"])
        self.assertIn('image.loading = ', html)
        self.assertIn("default-src 'none'", html)

    def test_only_generated_local_crop_paths(self):
        for path in ("https://video/cam/1.jpg", "//server/photo.jpg", "crops/../1.jpg",
                     "crops/cam/%2e%2e/1.jpg", "crops/cam/1.svg", r"crops\cam\1.jpg"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                render([track(path)], summary())

    def test_proposal_and_held_output_remain_distinct(self):
        row = dict(track(), prediction="VAN", reviewed_output="UNKNOWN", class_review=True,
                   tracking_review=False, flags=[], reference_switch=False)
        html = render([row], summary())
        stored, = json.loads(html.split('id="data">')[1].split("</script>")[0])
        self.assertEqual(stored["prediction"], "VAN")
        self.assertEqual(stored["reviewed_output"], "UNKNOWN")
        self.assertTrue(stored["class_review"])
        self.assertFalse(stored["tracking_review"])

    def test_model_and_extra_holds_are_separately_counted(self):
        row = dict(track(), model_review=False, audit_hold="visual_identity_switch")
        html = render([row], summary() | {"counts": {"model_review": 0, "extra_audit": 1}})
        self.assertIn("0 model + 1 blind audit", html)
        stored, = json.loads(html.split('id="data">')[1].split("</script>")[0])
        self.assertFalse(stored["model_review"])
        self.assertEqual(stored["audit_hold"], "visual_identity_switch")
