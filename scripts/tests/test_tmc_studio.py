"""Exercise the retained recording adapter in disposable, model-free Studio runs."""

from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(find_spec("openpyxl") and find_spec("sqlalchemy"), "Use backend/.venv for Studio replay")
class StudioAdapter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        before = sys.path.copy()
        cls.addClassCleanup(setattr, sys, "path", before)
        cls.adapter = runpy.run_path(str(ROOT / "scripts/tmc-studio.py"))
        cls.fixture = runpy.run_path(str(ROOT / "backend/tests/test_recording_measurements.py"))["Fixture"]

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.src = self.fixture(self.base, [0.20, 0.25, 0.35, 0.40, 0.60, 0.65, 0.75, 0.80])
        self.src.directory = self.src.directory.rename(self.base / self.src.status["run_id"])
        self.log = self.src.directory / "worker.ndjson"
        self.seal()
        self.output = self.base / "draft"
        self.config = self.base / "plan.json"
        self.config.write_text(
            json.dumps(
                {
                    "kind": "turning",
                    "clock_verified": True,
                    "clock_offset_ms": 123,
                    "gates": [
                        dict(
                            name="N",
                            line=[0.1, 0.3, 0.9, 0.3],
                            role="entry",
                            enter_direction="negative_to_positive",
                        ),
                        dict(
                            name="S",
                            line=[0.1, 0.7, 0.9, 0.7],
                            role="exit",
                            enter_direction="positive_to_negative",
                        ),
                    ],
                    "routes": [dict(origin="N", destination="S", turn="through", id="through1")],
                }
            ),
            encoding="utf-8",
        )

    def seal(self):
        self.src.write_log()
        self.src.status["worker_trace_sha256"] = sha256(self.log.read_bytes()).hexdigest()
        self.src.save("status.json", self.src.status)

    def recount(self, **kw):
        return self.adapter["run"](self.src.directory, self.config, self.output, **kw)

    def test_complete_elapsed_draft_and_source_preservation(self):
        def hashes():
            return {f.name: sha256(f.read_bytes()).hexdigest() for f in self.src.directory.iterdir()}

        before = hashes()
        report = self.recount(sensitivity=True)
        self.assertEqual(report["summary"]["total"], 1)
        self.assertFalse(report["plan"]["clock_verified"])
        self.assertEqual(report["plan"]["clock_offset_ms"], 0)
        self.assertEqual(report["summary"]["unknown"], 1)
        self.assertEqual(report["summary"]["coverage"], "unverified")
        draft = json.loads((self.output / "ledger.json").read_bytes())
        (trip,) = draft["events"]
        self.assertEqual((trip["entry_us"], trip["exit_us"]), (150000, 550000))
        self.assertTrue((self.output / "tmc-draft.xlsx").is_file())
        self.assertEqual(hashes(), before)
        with self.assertRaisesRegex(ValueError, "new output"):
            self.recount()

    def field_evidence(self, *, votes=None, drift=0, missing=(), competitor=False):
        from study_classification.itc import detail
        from study_classification.recording_uvh26 import UVH26_MODEL
        from traffic_api.field_transport import signature
        from vision.field_dense import DENSE_PRECISION_POLICY, dense_precision_digest
        from vision.field_geometry import FrameGeometry

        field = self.base / "field"
        field.mkdir()
        frames = len(self.src.times)
        manifest = dict(
            sha=self.src.status["input_sha256"], frames=frames, samples=4, session="different-session"
        )
        (field / "complete.json").write_text(json.dumps([manifest]))
        geometry = FrameGeometry(1)
        ids = [47, 88] if competitor else [47]
        for i, t in enumerate(self.src.times, 1):
            box = self.src.rows[i]["objects"][0]["box"]
            geometry.append(t + (drift if i == 4 else 0), [] if i in missing else [(k, box) for k in ids])
        votes = votes if votes is not None else {"Hatchback": 3}
        result = dict(
            **geometry.export(),
            sequence=0,
            frames=frames,
            session_frames=frames,
            session_id=manifest["session"],
            session_break="start",
            session_uvh_samples=4,
            uvh_samples=4,
            policy_id=DENSE_PRECISION_POLICY,
            policy_sha256=dense_precision_digest(10),
            model_sha256=UVH26_MODEL["checkpoint_sha256"],
            detector_sha256=json.loads((ROOT / "models/model-manifest.json").read_bytes())["onnx_export"][
                "sha256"
            ],
            software_sha256=signature(ROOT),
            scene_profile="dense_precision",
            tracks=len(ids),
            counts={"LV": len(ids)},
            tracks_detail=[
                dict(
                    track_id=tid,
                    observed_frames=frames - len(missing),
                    first_frame=1,
                    last_frame=frames,
                    last_box=[round(v, 6) for v in box],
                    label="car",
                    label_consistent=True,
                    reason="consistent_track_votes",
                    study_class="LV",
                    supporting_views=3,
                    **detail("LV", 3, votes),
                )
                for tid in ids
            ],
            review_candidates=[],
        )
        (field / "000.json").write_text(json.dumps(result))
        return field

    def test_field_uses_both_gates_and_keeps_proposals_pending(self):
        field = self.field_evidence()
        report = self.recount(field_evidence=field)
        self.assertEqual(report["summary"]["unknown"], 0)
        self.assertEqual(report["quality"]["class_proposals"], 1)
        self.assertEqual(report["summary"]["coverage"], "unverified")
        self.assertEqual(
            report["source"]["field_evidence"]["result_sha256"],
            sha256((field / "000.json").read_bytes()).hexdigest(),
        )
        (trip,) = json.loads((self.output / "ledger.json").read_bytes())["events"]
        self.assertEqual(trip["decision"], "pending")
        self.assertEqual(trip["class_field_track"], 47)
        self.assertEqual(trip["track_id"], 1)
        self.assertEqual(trip["class_proposal"], trip["vehicle_class"])
        self.assertEqual(trip["vehicle_class"], "CAR")
        self.assertEqual(trip["class_matched_frames"], trip["class_observed_frames"])

    def test_competing_field_boxes_are_not_transferred(self):
        report = self.recount(field_evidence=self.field_evidence(competitor=True))
        self.assertEqual(report["summary"]["unknown"], 1)

    def test_missing_exit_excludes_an_otherwise_matched_vehicle(self):
        report = self.recount(field_evidence=self.field_evidence(missing=(5, 6, 7)))
        self.assertEqual(report["summary"]["unknown"], 1)

    def test_conflicting_native_classes_are_not_transferred(self):
        report = self.recount(field_evidence=self.field_evidence(votes={"Sedan": 3, "LCV": 1}))
        self.assertEqual(report["summary"]["unknown"], 1)

    def test_corroboration_retains_agreeing_primary_votes_without_inflating_support(self):
        field = self.field_evidence(votes={"Hatchback": 3, "Sedan": 1})
        worker = field / "000.json"
        result = json.loads(worker.read_bytes())
        result["tracks_detail"][0]["reason"] = "corroborated_field_views"
        worker.write_text(json.dumps(result))
        self.recount(field_evidence=field)
        (trip,) = json.loads((self.output / "ledger.json").read_bytes())["events"]
        self.assertEqual((trip["vehicle_class"], trip["class_views"], trip["class_support"]), ("CAR", 4, 3))

    def test_wrong_field_sha_and_invalid_votes_are_rejected_before_publication(self):
        field = self.field_evidence()
        manifest = field / "complete.json"
        original = manifest.read_bytes()
        manifest.write_bytes(original.replace(self.src.status["input_sha256"].encode(), b"f" * 64))
        with self.assertRaisesRegex(ValueError, "digest"):
            self.recount(field_evidence=field)
        manifest.write_bytes(original)
        worker = field / "000.json"
        row = json.loads(worker.read_bytes())
        row["tracks_detail"][0]["itc_auto"] = "BUS"
        worker.write_text(json.dumps(row))
        with self.assertRaisesRegex(ValueError, "disagrees"):
            self.recount(field_evidence=field)
        self.assertFalse(self.output.exists())

    def test_every_field_presentation_time_is_checked(self):
        with self.assertRaisesRegex(ValueError, "presentation"):
            self.recount(field_evidence=self.field_evidence(drift=20_000))
        self.assertFalse(self.output.exists())

    def test_field_receipt_digest_and_pinned_provenance(self):
        field = self.field_evidence()
        worker, manifest = field / "000.json", field / "complete.json"
        original = worker.read_bytes()
        result = json.loads(original)
        for key in ("model_sha256", "policy_sha256", "software_sha256", "detector_sha256"):
            worker.write_text(json.dumps(result | {key: "9" * 64}))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "identity"):
                self.recount(field_evidence=field)
        clip = json.loads(manifest.read_bytes())[0]
        clip["result_sha256"] = sha256(original).hexdigest()
        manifest.write_text(json.dumps([clip]))
        with self.assertRaisesRegex(ValueError, "result digest"):
            self.recount(field_evidence=field)
        worker.write_bytes(original)
        metrics = self.recount(field_evidence=field)
        self.assertTrue(metrics["source"]["field_evidence"]["result_digest_in_manifest"])

    def test_multiple_clips_and_incomplete_geometry_are_rejected(self):
        field = self.field_evidence()
        manifest = field / "complete.json"
        original = manifest.read_bytes()
        manifest.write_text(json.dumps(json.loads(original) * 2))
        with self.assertRaisesRegex(ValueError, "one complete"):
            self.recount(field_evidence=field)
        manifest.write_bytes(original)
        worker = field / "000.json"
        result = json.loads(worker.read_bytes())
        result["tracks_detail"][0]["observed_frames"] -= 1
        worker.write_text(json.dumps(result))
        with self.assertRaisesRegex(ValueError, "observation count"):
            self.recount(field_evidence=field)
        self.assertFalse(self.output.exists())

    def test_ambiguous_ownership_and_mid_route_id_switches_are_vetoed(self):
        from traffic_api.tmc_studio_evidence import StudioEvidence, _pairs

        box = [0.2, 0.3, 0.4, 0.5]
        self.assertEqual(_pairs([(1, "car", box), (2, "car", box)], [(47, *box)]), {})
        field = StudioEvidence(self.field_evidence(), self.src.status)
        for i, t in enumerate(self.src.times, 1):
            field.observe(i, t, [])
        field.history[1] = [(i, "car", 47) for i in range(2, 8)]
        field.history[2] = [(i, "car", 47 if i < 6 else 88) for i in range(2, 8)]
        events = [
            dict(track_id=k, kind="movement", entry_before=2, entry_frame=3, exit_before=6, exit_frame=7)
            for k in (1, 2)
        ]
        field.classify(events)
        self.assertFalse(any("class_proposal" in event for event in events))

    def test_strong_field_consensus_needs_unique_both_gate_studio_evidence(self):
        from study_classification.tmc_vehicle import TrackEvidence
        from traffic_api.tmc_studio_evidence import StudioEvidence

        def classify(unstable=False, missing=(), repeat=False):
            field = StudioEvidence.__new__(StudioEvidence)
            votes = json.dumps({"Sedan": 12, "Two-wheeler": 1})
            evidence = TrackEvidence()
            row = dict(label="car", native_votes=votes, label_consistent=True, study_class="LV",
                       observed_frames=13, reason="consistent_track_votes", supporting_views=12,
                       itc_reason="conflicting_native_classes")
            evidence.observe(row)
            field.frames = iter(())
            field.seen = {9:13}
            field.tracks = {9:row}
            field.eligible = {}
            field.consensus = {9:evidence}
            field.history = {2:[(i,"car",None if i in missing else 9) for i in range(1,14)]}
            trip = dict(track_id=2, kind="movement", entry_before=1, entry_frame=2,
                        exit_before=12, exit_frame=13, unstable=unstable)
            field.classify([trip,dict(trip)] if repeat else [trip])
            return trip

        approved = classify()
        self.assertEqual(approved["class_proposal"], "CAR")
        self.assertEqual(approved["field_vehicle_class"], "UNKNOWN")
        self.assertEqual(approved["class_support"],12)
        for trip in (classify(unstable=True), classify(missing=(1,2,3)), classify(missing=(5,6)),
                     classify(repeat=True)):
            self.assertNotIn("class_proposal",trip)

    def test_studio_plan_conversion(self):
        value = dict(
            turns=dict(
                approaches=[
                    dict(
                        key="north",
                        label="Incoming",
                        start=[0.1, 0.3],
                        end=[0.9, 0.3],
                        enter_direction="negative_to_positive",
                    ),
                    dict(
                        key="south",
                        label="Outgoing",
                        start=[0.1, 0.7],
                        end=[0.9, 0.7],
                        enter_direction="positive_to_negative",
                    ),
                ],
                routes=[dict(from_approach="north", to_approach="south", turn="through")],
            )
        )
        self.config.write_text(json.dumps(value), encoding="utf-8")
        report = self.recount()
        self.assertEqual(report["summary"]["counts"][0]["approach"], "Incoming")
        self.assertEqual(report["summary"]["counts"][0]["total"], 1)

    def test_score_complete_manual_reference(self):
        observations = self.base / "observer.json"
        observations.write_text(
            json.dumps(
                [
                    dict(
                        session_id=self.src.status["session_id"],
                        route_id="through1",
                        entry_us=150000,
                        exit_us=550000,
                        vehicle_class="CAR",
                    )
                ]
            )
        )
        report = self.recount(reference=observations, tolerance_ms=0)
        self.assertEqual(report["context"]["validation"]["matched"], 1)
        self.assertEqual(report["context"]["validation"]["class_unresolved"], 1)

    def test_missing_or_wrong_trace_digest(self):
        for digest in (None, "a" * 64):
            self.src.save("status.json", self.src.status | {"worker_trace_sha256": digest})
            with self.assertRaises(ValueError):
                self.recount()
            self.assertFalse(self.output.exists())

    def test_media_hash(self):
        media = self.src.directory / "retained-input.mp4"
        media.write_bytes(b"x" * media.stat().st_size)
        with self.assertRaisesRegex(ValueError, "input digest"):
            self.recount()
        self.assertFalse(self.output.exists())

    def test_missing_frame_rejected_with_valid_trace_digest(self):
        del self.src.rows[3]
        self.seal()
        with self.assertRaisesRegex(ValueError, "sequence"):
            self.recount()
        self.assertFalse(self.output.exists())

    def test_incomplete_or_pending_run(self):
        for updates in (
            {"state": "stopped"},
            {"journal_pending": 1},
            {"processed_frames": 7},
            {"rejected_frames": 1},
            {"drain_state": "pending"},
            {"persisted_tracks": 2},
        ):
            self.src.save("status.json", self.src.status | updates)
            with self.assertRaises(ValueError):
                self.recount()
            self.assertFalse(self.output.exists())

    def test_disallow_nested_output(self):
        self.output = self.src.directory / "draft"
        with self.assertRaisesRegex(ValueError, "outside"):
            self.recount()


if __name__ == "__main__":
    unittest.main()
