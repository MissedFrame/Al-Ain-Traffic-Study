"""Exercise the desktop reader against the same closed-shift fixture as the field exporter."""
import csv
from io import BytesIO, StringIO
import json
from unittest.mock import patch
import os
import unittest
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient

import test_field_export as field
from traffic_api.desktop_review import review_router

BASE = "/api/field/cam01/studio"


class DesktopReviewTests(unittest.TestCase):
    def setUp(self):
        self.field = field.FieldExportTests()
        self.field.setUp()
        self.addCleanup(self.field.doCleanups)
        self.field.fixture()
        app = FastAPI()
        app.include_router(review_router(self.field.home))
        self.client = self.enterContext(TestClient(app))

    def page(self, **params):
        return self.client.get(BASE, params={**self.field.query, **params})

    def test_known_repeat_is_advisory_in_both_queues_and_closeout(self):
        # Every counted vehicle can be corrected. Repeats remain a separate advisory.
        for repeat in (False, True):
            with self.field.store.db() as db:
                rows = db.execute("SELECT seq,result FROM segments ORDER BY seq").fetchall()
                for seq, raw in rows:
                    result = json.loads(raw)
                    result.update(counts={"LV": 1}, review_candidates=[])
                    track, = result["tracks_detail"]
                    track.update(study_class="LV", reason="consistent_track_votes", last_box=[0.2, 0.3, 0.6, 0.7])
                    if seq and repeat:
                        track["crossings"] = result["crossings"] = 2
                        result["events"] = [dict(track_id=1, crossing_index=2, direction="positive_to_negative",
                                                 elapsed_us=3_200_000, study_class="LV")]
                    db.execute("UPDATE segments SET result=? WHERE seq=?", (json.dumps(result), seq))
            page = self.field.get("review").json()
            self.assertEqual(page["total"], 1)
            self.assertEqual(page["crossing_classes"], {"LV": 1 + int(repeat)})
            self.assertEqual(self.page(filter="repeats").json()["total"], int(repeat))
            item, = self.page(filter="all").json()["items"]
            self.assertEqual((item["eligible"], item["repeat_crossing"]), (1, int(repeat)))
            self.assertEqual(len(item["events"]), 1 + int(repeat))
        status = self.field.client.post(field.BASE + "/review", json=self.field.intent).status_code
        self.assertEqual(status, 200)
        self.assertEqual(page["items"][0]["repeat_crossing"], 1)
        self.assertEqual(self.field.get("review").json()["crossing_classes"], {"HV": 2})
        with ZipFile(BytesIO(self.field.get("package").content)) as package:
            row, = csv.DictReader(StringIO(package.read("review_queue.csv").decode()))
            self.assertEqual((row["repeat_crossing"], row["conflict"]), ("1", "0"))
            events = list(csv.DictReader(StringIO(package.read("events.csv").decode())))
            self.assertEqual([e["crossing_index"] for e in events], ["1", "2"])
            self.assertTrue(all(e["automatic_class"] == "LV" and e["effective_class"] == "HV" for e in events))

    def test_single_classified_crossing_corrected_with_detailed_evidence(self):
        from study_classification.itc import detail

        with self.field.store.db() as db:
            for seq, raw in db.execute("SELECT seq,result FROM segments ORDER BY seq").fetchall():
                result = json.loads(raw)
                result.update(counts={"LV": 1}, review_candidates=[])
                track, = result["tracks_detail"]
                track.update(study_class="LV", supporting_views=3, reason="consistent_track_votes",
                             last_box=[0.2, 0.3, 0.6, 0.7], **detail("LV", 3, {"Sedan": 3}))
                db.execute("UPDATE segments SET result=? WHERE seq=?", (json.dumps(result), seq))
        item, = self.page().json()["items"]
        self.assertEqual((item["eligible"], item["repeat_crossing"], item["conflict"]), (1, 0, 0))
        self.assertEqual((item["native_label"], item["itc_auto"], item["itc_class"]), ("Sedan", "CAR", "CAR"))
        body = dict(self.field.intent, label="VAN")
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=body).status_code, 422)
        body["reviewer_evidence"] = "Vehicle schedule V4, 3.2t"
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=body).status_code, 200)
        edited, = self.page(filter="reviewed").json()["items"]
        self.assertEqual((edited["automatic"], edited["itc_auto"], edited["itc_class"]), ("LV", "CAR", "VAN"))
        self.assertEqual(edited["revisions"][0]["reviewer_evidence"], body["reviewer_evidence"])
        self.assertEqual(self.page(filter="itc_pending").json()["total"], 0)
        with ZipFile(BytesIO(self.field.get("package").content)) as package:
            event, = csv.DictReader(StringIO(package.read("itc_events.csv").decode()))
            self.assertEqual((event["automatic_class"], event["effective_class"]), ("CAR", "VAN"))
            summary, = csv.DictReader(StringIO(package.read("itc_directional_15min.csv").decode()))
            self.assertEqual((summary["effective_class"], summary["crossings"]), ("VAN", "1"))
            review, = csv.DictReader(StringIO(package.read("reviews.csv").decode()))
            self.assertEqual(review["reviewer_evidence"], body["reviewer_evidence"])

    def test_legacy_manual_group_stays_unresolved_for_detailed_review(self):
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=self.field.intent).status_code, 200)
        pending = self.page(filter="itc_pending").json()
        self.assertEqual((pending["total"], pending["itc_pending"]), (1, 1))
        self.assertEqual(pending["items"][0]["itc_class"], "UNKNOWN")

    def test_three_wheeler_resolves_broad_queue_only_until_a_supported_detail_is_reviewed(self):
        body = dict(self.field.intent, label="3W")
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=body).status_code, 200)
        broad = self.page(filter="unclassified_crossings").json()
        self.assertEqual((broad["total"], broad["unknown_crossings"], broad["itc_pending"]), (0, 0, 1))
        item, = self.page(filter="itc_pending").json()["items"]
        self.assertEqual((item["manual"], item["itc_class"]), ("3W", "UNKNOWN"))
        body.update(label="OTHER", revision=1, reviewer_evidence="Three-wheeler verified on frame 3")
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=body).status_code, 200)
        self.assertEqual(self.page(filter="itc_pending").json()["total"], 0)
        item, = self.page(filter="reviewed").json()["items"]
        self.assertEqual([r["label"] for r in item["revisions"]], ["OTHER", "3W"])
        self.assertEqual(item["itc_class"], "OTHER")

    def test_final_track_links_prior_crossing_and_revision_history(self):
        page = self.page(filter="crossings")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("private@", page.text)
        self.assertNotIn(str(self.field.home), page.text)
        self.assertEqual(page.json()["unknown_crossings"], 1)
        item, = page.json()["items"]
        self.assertEqual(item["automatic"], "UNKNOWN")
        self.assertEqual((item["seq"], item["frame_index"]), (1, 0))
        self.assertEqual([c["seq"] for c in item["clips"]], [0, 1])
        event, = item["events"]
        self.assertEqual((event["seq"], event["seek"]), (0, 1.2))
        self.assertTrue(item["eligible"])
        self.assertEqual(self.page(filter="reviewed").json()["total"], 0)
        for revision, label in enumerate(("HV", "MV")):
            body = dict(self.field.intent, revision=revision, label=label)
            self.assertEqual(self.field.client.post(field.BASE + "/review", json=body).status_code, 200)
            self.assertEqual(self.field.client.post(field.BASE + "/review", json=body).status_code, 409)
        self.assertEqual(self.page(filter="unknown").json()["total"], 0)
        self.assertEqual(self.page(filter="conflict").json()["total"], 1)
        data = self.page(filter="reviewed", cursor=12).json()
        self.assertEqual((data["unknown_crossings"], data["cursor"], data["reviewed"]), (0, 0, 1))
        current, = data["items"]
        self.assertEqual(current["automatic"], "UNKNOWN")
        self.assertEqual(current["manual"], "MV")
        self.assertEqual([r["label"] for r in current["revisions"]], ["MV", "HV"])
        self.assertEqual(self.page(filter="invalid").status_code, 422)

    def test_unclassified_crossing_filter_uses_current_decision_and_preserves_vote_counts(self):
        mode = "unclassified_crossings"
        self.assertNotIn("uvh_evidence", self.page(filter=mode).json()["items"][0])
        counts = dict(primary=4, extra=2, unmatched=2, unmapped=0, weak=3, strong=1,
                      family_conflicts=2, supplemental_conflicts=1)
        with self.field.store.db() as db:
            raw = db.execute("SELECT result FROM segments WHERE seq=1").fetchone()[0]
            result = json.loads(raw)
            result["tracks_detail"][0]["uvh_evidence"] = dict(counts, extra_private="sensitive-value")
            db.execute("UPDATE segments SET result=? WHERE seq=1", (json.dumps(result),))
        page = self.page(filter=mode)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("sensitive-value", page.text)
        item, = page.json()["items"]
        self.assertEqual(item["uvh_evidence"], counts)
        self.assertEqual(len(item["events"]), 1)
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=self.field.intent).status_code, 200)
        self.assertEqual(self.page(filter=mode).json()["total"], 0)
        self.assertEqual(self.page(filter="crossings").json()["total"], 1)

    def test_overhead_hint_never_relabels_unknown_or_overrides_decision(self):
        from traffic_api.field_export import _review_hint
        from vision.field_overhead import DIGEST
        hint = dict(category="car", source="visdrone", views=3, first_frame=1, last_frame=4,
                    span_us=700_000, min_confidence=.71)
        with self.field.store.db() as db:
            raw = db.execute("SELECT result FROM segments WHERE seq=1").fetchone()[0]
            result = json.loads(raw)
            result.update(profile=dict(scene_profile="overhead"), detector_sha256=DIGEST, review_candidates=[])
            track = result["tracks_detail"][0]
            track.update(reason="unmatched", supporting_views=0, observed_frames=4,
                         label="car", label_consistent=True, review_hint=dict(hint, private="test-secret"))
            db.execute("UPDATE segments SET result=? WHERE seq=1", (json.dumps(result),))
        # The stock fixture flags a conflict in the earlier segment of the
        # same track. It must still suppress the newer hint.
        self.assertNotIn("review_hint", self.page(filter="unclassified_crossings").json()["items"][0])
        with self.field.store.db() as db:
            previous = json.loads(db.execute("SELECT result FROM segments WHERE seq=0").fetchone()[0])
            previous["tracks_detail"][0].update(reason="unsampled", study_class="UNKNOWN", supporting_views=0)
            db.execute("UPDATE segments SET result=? WHERE seq=0", (json.dumps(previous),))
        page = self.page(filter="unclassified_crossings")
        self.assertNotIn("test-secret", page.text)
        item, = page.json()["items"]
        self.assertEqual(item["automatic"], "UNKNOWN")
        self.assertEqual(item["review_hint"], hint)
        self.assertEqual(page.json()["unknown_crossings_by_tracker"], {"car or van": 1})
        self.assertEqual(item["observed_frames"], 4)
        from traffic_api.field_export import _tracking_type
        for bad in (dict(label_consistent=False), dict(observed_frames=2), dict(label="HV"),
                    dict(label_consistent=None), dict(observed_frames=5)):
            self.assertEqual(_tracking_type(track | bad, result), (None, None))
        self.assertEqual(item["support"], 0)
        self.assertIsNone(_review_hint(track, dict(result, detector_sha256="abc"), None))
        self.assertIsNone(_review_hint(dict(track, study_class="HV"), result, None))
        for bad in (dict(category="LV"), dict(views=True), dict(views=2), dict(span_us=1),
                    dict(first_frame=0), dict(last_frame=7), dict(min_confidence=.64)):
            self.assertIsNone(_review_hint(dict(track, review_hint=hint | bad), result, None))
        self.assertEqual(self.field.client.post(field.BASE + "/review", json=self.field.intent).status_code, 200)
        edited, = self.page(filter="crossings").json()["items"]
        self.assertNotIn("review_hint", edited)
        self.assertNotIn("tracking_type", edited)
        self.assertEqual(self.page(filter="crossings").json()["unknown_crossings_by_tracker"], {})
        self.assertEqual((edited["automatic"], edited["manual"]), ("UNKNOWN", "HV"))

    def test_inconsistent_vote_diagnostics_are_omitted(self):
        from traffic_api.field_export import _vote_detail
        counts = dict(primary=2, extra=0, unmatched=1, unmapped=0, weak=0, strong=1,
                      family_conflicts=0, supplemental_conflicts=0)
        self.assertEqual(_vote_detail(counts), counts)
        for bad in [None, [], {}, dict(counts, extra=True), dict(counts, unmatched=-1),
                    dict(counts, strong=2), dict(counts, family_conflicts=3)]:
            self.assertIsNone(_vote_detail(bad))

    def recording(self):
        item, = self.page().json()["items"]
        return f"{BASE}/{item['epoch']}/{item['seq']}", dict(self.field.query, sha=item["sha"])

    def test_range_integrity_and_failed_hash_with_preserved_metadata(self):
        path, params = self.recording()
        valid = self.client.get(path, params=params, headers={"range": "bytes=2-5"})
        self.assertEqual((valid.status_code, valid.content), (206, b"xtur"))
        self.assertEqual(valid.headers["cache-control"], "no-store")
        for invalid in [dict(params, sha="0"*64), dict(params, shift_id="missing")]:
            self.assertEqual(self.client.get(path, params=invalid).status_code, 409)
        self.assertEqual(self.client.get(path.replace("cam01", "cam02"), params=params).status_code, 409)
        self.assertEqual(self.client.get(path + "/frame", params=dict(params, index=2)).status_code, 409)
        original = self.field.last.stat()
        self.field.last.write_bytes(b"changed")
        os.utime(self.field.last, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.assertEqual(self.client.get(path, params=params).status_code, 409)

    def test_pending_and_active_shifts_block_playback(self):
        path, params = self.recording()
        with self.field.store.db() as db:
            db.execute("UPDATE segments SET state='queued' WHERE seq=0")
        self.assertEqual(self.page().status_code, 409)
        self.assertEqual(self.client.get(path, params=params).status_code, 409)
        with self.field.store.db() as db:
            db.execute("UPDATE segments SET state='done'")
            db.execute("UPDATE controls SET until=9999999999")
        self.assertEqual(self.page().status_code, 409)
        self.assertEqual(self.client.get(path, params=params).status_code, 409)

    def test_frame_number_decoded_only_from_verified_path(self):
        path, params = self.recording()
        with patch("traffic_api.desktop_review.subprocess.run") as decode:
            decode.return_value.stdout = b"\xff\xd8sample\xff\xd9"
            decode.return_value.returncode = 0
            response = self.client.get(path + "/frame", params=dict(params, index=1))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/jpeg")
        self.assertIn(str(self.field.last), decode.call_args.args[0])
        self.assertIn("select=eq(n\\,1)", decode.call_args.args[0])
