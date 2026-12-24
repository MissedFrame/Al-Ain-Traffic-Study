"""No model files or camera connections. Run real field vote and checkpoint paths."""

import json
import unittest
from copy import deepcopy
from types import SimpleNamespace

import test_field_worker as fixture
from test_field_movement_worker import profile as movement
from vision.field_coverage import CoverageVotes, EXTRA_HZ, POLICY, YOUNG_HITS, extra_due
from vision.field_state import CameraState
from vision.live_uvh import POLICY_ID


BOX = (0.2, 0.2, 0.6, 0.4)


def sample(votes, stamp, *, extra=False, label="car", match="sedan", score=0.91, neighbour=False):
    objects = {1: (label, BOX)}
    if neighbour:
        objects[2] = ("bicycle", BOX)
    frame = SimpleNamespace(epoch="episode", elapsed_us=stamp, frame_id=stamp + 1, objects=objects)
    detections = [(match, score, BOX)] if match else []
    if extra:
        votes.supplement(frame, detections)
    else:
        votes.score(frame, detections)
    return votes.recovery(1, label)


class SupplementalEvidenceTests(unittest.TestCase):
    def test_dense_and_overhead_keep_a_corroborating_primary_view(self):
        for scene in ("dense", "overhead_consensus"):
            with self.subTest(scene=scene):
                state = CameraState("cam", "epoch", None, {"scene_profile":scene})
                self.assertEqual(state.dense_recovery, scene != "dense")
                votes = state.votes
                sample(votes, 40_000, extra=True)
                sample(votes, 280_000, extra=True)
                sample(votes, 320_000)
                self.assertEqual(sample(votes, 560_000, extra=True), ("LV", "corroborated_field_views", 3))
                self.assertIsNone(sample(votes, 810_000, extra=True, match="van"))

    def test_opposite_source_middle_can_rescue_an_otherwise_extra_only_trio(self):
        for change in (None, "conflict", "weak", "too_close", "legacy"):
            votes = CoverageVotes("episode", mixed_middle=change != "legacy")
            sample(votes, 40_000, extra=True)
            sample(votes, 280_000, extra=True)
            sample(votes, 320_000, match="van" if change == "conflict" else "sedan",
                   score=.59 if change == "weak" else .90)
            decision = sample(votes, 519_999 if change == "too_close" else 560_000, extra=True)
            if change:
                self.assertIsNone(decision, change)
            else:
                self.assertEqual(decision, ("LV", "corroborated_field_views", 3))
                self.assertEqual([(t, extra) for t, _, extra in votes.support[1]],
                                 [(40_000, True), (320_000, False), (560_000, True)])
                self.assertFalse(votes.middle)
                self.assertIsNone(sample(votes, 770_000, extra=True, match="van"))

    def test_alternate_does_not_displace_ready_original_evidence(self):
        votes = CoverageVotes("episode", mixed_middle=True)
        sample(votes, 0, extra=True)
        sample(votes, 200_000, extra=True)
        sample(votes, 390_000)
        self.assertEqual(sample(votes, 500_000), ("LV", "corroborated_field_views", 3))
        self.assertEqual([t for t, _, _ in votes.support[1]], [0, 200_000, 500_000])
        self.assertFalse(votes.middle)

    def test_only_new_confirmed_observations_can_request_an_extra_frame(self):
        obj = dict(observed=True, confirmed=True, label="car", track_hits=3)
        self.assertTrue(extra_due(dict(objects=[obj]), 250_000, 0))
        self.assertFalse(extra_due(dict(objects=[obj]), 249_999, 0))
        for change in (dict(observed=False), dict(confirmed=False), dict(label="person"),
                       dict(track_hits=YOUNG_HITS + 1), dict(track_hits=0)):
            self.assertFalse(extra_due(dict(objects=[obj | change]), 260_000, 0))

    def test_extra_requires_primary_evidence_and_unanimous_independent_support(self):
        votes = CoverageVotes("episode")
        sample(votes, 0)
        sample(votes, 199_999, extra=True)
        self.assertIsNone(sample(votes, 200_000, extra=True))
        self.assertIsNone(sample(votes, 499_999))
        self.assertEqual(sample(votes, 500_000), ("LV", "corroborated_field_views", 3))
        self.assertEqual(votes.tracks[1].decision[0], "UNKNOWN")
        self.assertEqual(len(votes.support[1]), 3)
        # A dissenting supplemental observation withdraws the opinion.
        self.assertIsNone(sample(votes, 550_000, extra=True, match="van"))
        self.assertIsNone(votes.support[1])
        only = CoverageVotes("episode")
        for stamp in (0, 250_000, 500_000):
            self.assertIsNone(sample(only, stamp, extra=True))
        self.assertEqual(only.tracks, {})

    def test_late_primary_can_replace_the_last_extra_but_never_bypass_vetoes(self):
        for changes in ({}, dict(score=0.599), dict(match="van"), dict(match="autorickshaw"),
                        dict(label="motorcycle"), dict(neighbour=True), dict(match=None)):
            with self.subTest(changes=changes):
                votes = CoverageVotes("episode")
                for stamp in (0, 250_000, 500_000):
                    self.assertIsNone(sample(votes, stamp, extra=True))
                verdict = sample(votes, 540_000, **changes)
                if changes:
                    self.assertIsNone(verdict)
                else:
                    self.assertEqual(verdict, ("LV", "corroborated_field_views", 3))
                    self.assertEqual([(t, extra) for t, _, extra in votes.support[1]],
                                     [(0, True), (250_000, True), (540_000, False)])
                    self.assertIsNone(sample(votes, 750_000, extra=True, match="van"))

    def test_geometry_matches_are_accounted_for_separately_from_class_eligibility(self):
        votes = CoverageVotes("episode")
        for t, label, score in ((0, None, 1), (100_000, "autorickshaw", .95),
                                (200_000, "twowheeler", .40), (300_000, "twowheeler", .95)):
            self.assertIsNone(sample(votes, t, match=label, score=score))
        self.assertEqual(votes.metrics["uvh_primary_unmatched"], 1)
        self.assertEqual(votes.metrics["uvh_primary_unmapped"], 1)
        self.assertEqual(votes.metrics["uvh_primary_weak"], 1)
        self.assertEqual(votes.metrics["uvh_primary_strong"], 1)
        self.assertEqual(votes.metrics["uvh_primary_family_conflict"], 2)
        self.assertIsNone(votes.support[1])

    def test_weak_first_supplement_can_veto_but_cannot_supply_a_vote(self):
        for first in ("van", "sedan"):
            votes = CoverageVotes("episode")
            sample(votes, 0, extra=True, match=first, score=0.45)
            self.assertEqual(votes.support[1], [])
            sample(votes, 100_000)
            self.assertIsNone(sample(votes, 400_000, extra=True))
            verdict = sample(votes, 600_000)
            expected = ("LV", "corroborated_field_views", 3) if first == "sedan" else None
            self.assertEqual(verdict, expected)

    def test_crowded_gate_staggers_only_aligned_early_slots_and_preserves_ready_votes(self):
        from vision.field_state import counting_line
        state = CameraState("cam", "epoch", counting_line([0, .5, 1, .5]), {"scene_profile":"coverage"})
        objects = [dict(observed=True, confirmed=True, label="car", track_hits=4,
                        track_id=f"{state.session}:{k}", box=(x, .4, x+.08, .5)) for k,x in ((1,.2),(2,.65))]
        meta = {"objects":objects}
        self.assertFalse(state.extra_due(meta, 540_000, 1))
        self.assertTrue(state.extra_due(meta, 580_000, 1))
        self.assertTrue(state.extra_due({"objects":objects[:1]}, 540_000, 1))
        self.assertTrue(state.extra_due(meta, 760_000, 2))
        sample(state.votes, 0)
        sample(state.votes, 200_000)
        self.assertTrue(state.extra_due(meta, 540_000, 1))
        self.assertEqual(sample(state.votes, 540_000, extra=True)[0], "LV")
        self.assertTrue(state.extra_due(meta, 1_040_000, 3))

    def test_gate_reservation_never_displaces_a_ready_view_or_recovered_dissent_check(self):
        votes = CoverageVotes("episode")
        sample(votes, 320_000)
        sample(votes, 520_000)
        deadline = 850_000
        self.assertTrue(votes.defer_gate_slot([1], {1}, 760_000, deadline))
        self.assertFalse(votes.defer_gate_slot([1], set(), 760_000, deadline))
        self.assertFalse(votes.defer_gate_slot([1], {1}, 760_000, 819_999))
        self.assertFalse(votes.defer_gate_slot([1], {1}, 820_000, deadline))
        second = CoverageVotes("episode")
        sample(second, 200_000)
        sample(second, 400_000)
        votes.support[2] = second.support[1]
        self.assertFalse(votes.defer_gate_slot([1, 2], {1}, 760_000, deadline))
        self.assertEqual(sample(second, 700_000, extra=True)[0], "LV")
        self.assertFalse(votes.defer_gate_slot([1, 2], {1}, 760_000, deadline))

    def test_ambiguous_weak_unmapped_and_family_conflicts_stay_unknown(self):
        for change in (dict(neighbour=True), dict(score=0.59), dict(match="autorickshaw"),
                       dict(match="van"), dict(match="twowheeler"), dict(match=None)):
            with self.subTest(change=change):
                votes = CoverageVotes("episode")
                sample(votes, 0)
                sample(votes, 250_000, extra=True, **change)
                self.assertIsNone(sample(votes, 500_000))
        for match in ("truck", "twowheeler"):
            votes = CoverageVotes("episode")
            for stamp in (0, 250_000, 500_000):
                self.assertIsNone(sample(votes, stamp, extra=stamp == 250_000, match=match))

    def test_production_wins_even_if_later_withdrawn(self):
        votes = CoverageVotes("episode")
        for stamp in (0, 250_000, 500_000):
            sample(votes, stamp)
        self.assertEqual(votes.tracks[1].decision[0], "LV")
        self.assertIsNone(votes.support[1])
        sample(votes, 550_000, extra=True, match="van")
        self.assertEqual(votes.tracks[1].decision[0], "LV")
        for stamp in (750_000, 1_000_000):
            self.assertIsNone(sample(votes, stamp, match="van"))
        self.assertEqual(votes.tracks[1].decision, ("UNKNOWN", "conflicting_study_classes"))

    def test_weak_earlier_primary_dissent_still_vetoes_three_strong_matches(self):
        votes = CoverageVotes("episode")
        sample(votes, 0, match="van", score=0.45)
        sample(votes, 220_000)
        sample(votes, 470_000, extra=True)
        self.assertIsNone(sample(votes, 730_000))
        self.assertEqual(votes.tracks[1].decision[0], "UNKNOWN")
        self.assertEqual(len(votes.support[1]), 3)


class CoveragePipelineTests(unittest.TestCase):
    def new_engine(self):
        example = fixture.FieldWorkerTests()
        example.setUp()
        self.addCleanup(example.doCleanups)
        self.addCleanup(example.tearDown)
        predict = example.gpu.predict

        def sparse(frame):
            detections = predict(frame)
            return detections if frame.elapsed_us in (80_000, 280_000, 600_000) else []

        example.gpu.predict = sparse
        return example

    def run_segment(self, engine, length, seq=0, profile="coverage", **kw):
        task = engine.request(length=length, checkpoint_enabled=True, seq=seq, scene_profile=profile, **kw)
        return json.loads(json.dumps(engine.engine.process(task)))

    def test_extra_closes_a_gap_without_moving_or_retiming_the_crossing(self):
        a, b = self.new_engine(), self.new_engine()
        plain = self.run_segment(a, 16, profile=None)
        extra = self.run_segment(b, 16)
        self.assertEqual(plain["policy_id"], POLICY_ID)
        self.assertNotIn("coverage_bucket", plain["checkpoint"])
        self.assertEqual(extra["policy_id"], POLICY)
        self.assertNotEqual(extra["policy_sha256"], plain["policy_sha256"])
        self.assertEqual(extra["policy_sha256"], extra["checkpoint"]["policy"])
        self.assertEqual(plain["counts"]["UNKNOWN"], 1)
        self.assertEqual(extra["counts"]["LV"], 1)
        self.assertEqual(extra["crossing_counts"]["LV"], 1)
        self.assertEqual(extra["tracks_detail"][0]["reason"], "corroborated_field_views")
        self.assertEqual(plain["events"], [dict(extra["events"][0], study_class="UNKNOWN")])
        original = [row[2] for row in a.gpu.transactions]
        tested = [row[2] for row in b.gpu.transactions]
        self.assertEqual(tested, sorted(set(tested)))
        self.assertEqual(original, [t for t in tested if t in original])
        self.assertEqual(extra["telemetry"]["coverage_samples"], len(tested) - len(original))
        self.assertLessEqual(len(tested) - len(original), EXTRA_HZ)

    def test_resume_has_identical_results_and_rejects_damaged_or_mismatched_state(self):
        first, peer = self.new_engine(), self.new_engine()
        head = self.run_segment(first, 8)
        self.assertEqual(head["counts"]["UNKNOWN"], 1)
        saved = head["checkpoint"]
        self.assertEqual(len(saved["coverage_support"][0][1]), 2)
        left = self.run_segment(first, 8, seq=1)
        right = self.run_segment(peer, 8, seq=1, restore_checkpoint=saved)
        for r in (left, right):
            r.pop("telemetry")
        self.assertEqual(left, right)
        self.assertEqual(right["counts"]["LV"], 1)
        self.assertEqual(right["crossing_counts"]["LV"], 1)
        for updates in ({"coverage_bucket": 999}, {"coverage_support": [[10000, []]]}):
            with self.assertRaises(ValueError):
                self.run_segment(peer, 8, seq=1, restore_checkpoint=saved | updates)
        bad = deepcopy(saved)
        bad["coverage_support"][0][1][1][0] = 80_001
        with self.assertRaises(ValueError):
            self.run_segment(peer, 8, seq=1, restore_checkpoint=bad)
        with self.assertRaises(ValueError):
            self.run_segment(peer, 8, seq=1, profile=None, restore_checkpoint=saved)

    def test_confirmed_frame_history_resumes_without_inventing_legacy_observations(self):
        a = self.new_engine()
        saved = self.run_segment(a, 8)["checkpoint"]
        full = self.run_segment(a, 8, seq=1)["tracks_detail"][0]
        self.assertTrue(full["label_consistent"])
        self.assertEqual(full["observed_frames"], full["last_frame"] - full["first_frame"] + 1)
        for updates in ({"observed_frames":True}, {"observed_frames":9}, {"label_consistent":"LV"}):
            bad = deepcopy(saved)
            bad["active"][0][1].update(updates)
            with self.assertRaises(ValueError):
                self.run_segment(self.new_engine(), 8, seq=1, restore_checkpoint=bad)
        old = deepcopy(saved)
        for key in ("observed_frames", "label_consistent"):
            del old["active"][0][1][key]
        restored = self.run_segment(self.new_engine(), 8, seq=1, restore_checkpoint=old)["tracks_detail"][0]
        self.assertNotIn("observed_frames", restored)
        self.assertNotIn("label_consistent", restored)

    def test_profiles_are_isolated_and_expired_tracks_release_supplementary_evidence(self):
        for mode in ("standard", "coverage", "dense", "overhead"):
            state = CameraState("cam01", "epoch", None, {"scene_profile": mode})
            self.assertEqual(state.coverage, mode != "standard")
            self.assertEqual(state.tracker.dense_traffic, mode == "dense")
        f = self.new_engine()
        self.run_segment(f, 8)
        empty = self.run_segment(f, 50, seq=1, pixel=0)
        self.assertEqual(empty["checkpoint"]["coverage_support"], [])
        self.assertEqual(empty["telemetry"]["coverage_samples"], 0)

    def test_family_abstention_visible_before_three_matches_and_after_restart(self):
        first = self.new_engine()
        first.gpu.predict = lambda frame: [
            ("Two-wheeler", .94, box) for _, box in frame.objects.values()
        ] if frame.elapsed_us == 80_000 else []
        head = self.run_segment(first, 6)
        row = head["tracks_detail"][0]
        self.assertEqual(row["study_class"], "UNKNOWN")
        self.assertEqual(row["reason"], "motorcycle_family_conflict")
        self.assertEqual(row["uvh_evidence"], dict(
            primary=3, extra=1, unmatched=3, strong=1, weak=0, unmapped=0,
            family_conflicts=1, supplemental_conflicts=0,
            veto="motorcycle_family_conflict", base_reason="insufficient_independent_views",
        ))
        saved = head["checkpoint"]
        for peer in (first, self.new_engine()):
            peer.gpu.predict = lambda frame: []
            changes = {} if peer is first else {"restore_checkpoint": saved}
            tail = self.run_segment(peer, 8, 1, **changes)
            current = tail["tracks_detail"][0]
            self.assertEqual(current["reason"], row["reason"])
            proof = current["uvh_evidence"]
            self.assertEqual(proof["strong"], 1)
            self.assertEqual(proof["family_conflicts"], 1)
            self.assertEqual(proof["unmatched"], proof["primary"] + proof["extra"] - 1)
            self.assertEqual(tail["counts"]["UNKNOWN"], 1)
        for change in ({"primary": -1}, {"extra": True}, {"unmatched": 100}, {"strong": 0},
                       {"family_conflicts": 2}, {"veto": "LV"}, {"base_reason": "LV"}):
            invalid = deepcopy(saved)
            invalid["active"][0][1]["uvh_evidence"].update(change)
            with self.assertRaises(ValueError):
                self.run_segment(self.new_engine(), 8, 1, restore_checkpoint=invalid)

    def test_standard_profile_preserves_competition_and_known_output_schema(self):
        engine = self.new_engine()
        head = self.run_segment(engine, 16, profile=None)
        evidence = head["tracks_detail"][0]["uvh_evidence"]
        self.assertEqual(evidence["primary"], head["uvh_samples"])
        self.assertEqual(evidence["extra"], 0)
        self.assertEqual(evidence["strong"], 2)
        self.assertNotIn("veto", evidence)
        known = self.run_segment(self.new_engine(), 16)
        self.assertNotIn("uvh_evidence", known["tracks_detail"][0])

    def test_weak_supplement_dissent_and_match_metrics_across_restart(self):
        first = self.new_engine()

        def weak(frame):
            if frame.elapsed_us == 160_000:
                return [("van", 0.45, box) for _, box in frame.objects.values()]
            return []

        first.gpu.predict = weak
        head = self.run_segment(first, 6)
        saved = head["checkpoint"]
        self.assertEqual(saved["coverage_pending_extra"], [[1, "MV"]])
        self.assertEqual(saved["coverage_support"], [[1, []]])
        self.assertEqual(head["telemetry"]["uvh_extra_weak"], 1)
        self.assertEqual(head["telemetry"]["uvh_primary_unmatched"], 3)
        for invalid in ([[1, "UNKNOWN"]], [[2, "LV"]], [[1, "MV"], [1, "LV"]]):
            with self.assertRaises(ValueError):
                self.run_segment(self.new_engine(), 20, 1, restore_checkpoint=saved | {
                    "coverage_pending_extra": invalid,
                })

        def later(frame):
            if frame.elapsed_us in (320_000, 560_000, 920_000):
                return [("sedan", 0.94, box) for _, box in frame.objects.values()]
            return []

        for peer in (first, self.new_engine()):
            peer.gpu.predict = later
            changes = {} if peer is first else {"restore_checkpoint": saved}
            tail = self.run_segment(peer, 20, 1, **changes)
            self.assertEqual(tail["telemetry"]["uvh_extra_weak"], 0)
            self.assertEqual(tail["telemetry"]["uvh_primary_strong"], 2)
            self.assertEqual(tail["telemetry"]["uvh_extra_strong"], 1)
            self.assertEqual(tail["counts"]["UNKNOWN"], 1)
            self.assertEqual(tail["tracks_detail"][0]["reason"], "supplemental_conflict")
            self.assertEqual(tail["tracks_detail"][0]["uvh_evidence"]["supplemental_conflicts"], 1)
            self.assertEqual(tail["checkpoint"]["coverage_pending_extra"], [])
            self.assertEqual(tail["checkpoint"]["coverage_support"], [[1, None]])

    def test_reserved_gate_slot_survives_resume_and_primary_dissent_still_vetoes(self):
        for dissent in (False, True):
            engine = self.new_engine()
            line = [0, .55, 1, .55]

            def predict(frame):
                if frame.elapsed_us == 800_000 and dissent:
                    return [("van", .95, box) for _, box in frame.objects.values()]
                if frame.elapsed_us in (320_000, 520_000, 840_000):
                    return [("sedan", .95, box) for _, box in frame.objects.values()]
                return []

            engine.gpu.predict = predict
            head = self.run_segment(engine, 20, line=line)
            self.assertEqual(head["telemetry"]["coverage_samples"], 3)
            self.assertEqual(head["checkpoint"]["coverage_bucket"], 2)
            peer = self.new_engine()
            peer.gpu.predict = predict
            for instance in (engine, peer):
                changes = {} if instance is engine else {"restore_checkpoint": head["checkpoint"]}
                tail = self.run_segment(instance, 2, 1, line=line, **changes)
                self.assertEqual(tail["telemetry"]["coverage_samples"], 1)
                self.assertEqual(tail["counts"]["LV"], int(not dissent))
                self.assertEqual(tail["crossing_counts"]["LV"], int(not dissent))
                if not dissent:
                    support = tail["checkpoint"]["coverage_support"][0][1]
                    self.assertEqual([(t, extra) for t, _, extra in support],
                                     [(320_000, False), (520_000, False), (840_000, True)])
                else:
                    self.assertEqual(tail["checkpoint"]["coverage_support"], [[1, None]])

    def test_gate_extension_requires_prior_primary_and_independent_observations(self):
        for near, anchored in ((True, True), (False, True), (True, False)):
            with self.subTest(near=near, anchored=anchored):
                engine = self.new_engine()
                line_y = 0.68 if near else 0.32
                line = [0, line_y, 1, line_y]

                def predict(frame):
                    if frame.elapsed_us == 1_040_000 or (anchored and frame.elapsed_us in (80_000, 320_000)):
                        return [("sedan", 0.94, box) for _, box in frame.objects.values()]
                    return []

                engine.gpu.predict = predict
                head = self.run_segment(engine, 25, line=line)
                saved = head["checkpoint"]
                self.assertEqual(head["counts"]["UNKNOWN"], 1)
                peer = self.new_engine()
                peer.gpu.predict = predict
                for instance in (engine, peer):
                    changes = {} if instance is engine else {"restore_checkpoint": saved}
                    tail = self.run_segment(instance, 6, 1, line=line, **changes)
                    expected = int(near and anchored)
                    self.assertEqual(tail["telemetry"]["coverage_samples"], expected)
                    self.assertEqual(tail["counts"]["LV"], expected)
                    self.assertEqual(tail["crossing_counts"]["LV"], expected)

    def test_movement_recovered_and_withdrawn_across_restart_without_new_gate_events(self):
        first = self.run_segment(self.new_engine(), 17, movement=movement())
        self.assertEqual(first["movement_counts"]["LV"], 1)
        self.assertEqual(first["movements"][0]["study_class"], "LV")
        resumed = self.new_engine()
        predict = resumed.gpu.predict

        def dissent(frame):
            if frame.elapsed_us == 760_000:
                return [("van", 0.94, box) for _, box in frame.objects.values()]
            return predict(frame)

        resumed.gpu.predict = dissent
        updated = self.run_segment(resumed, 9, seq=1, movement=movement(), restore_checkpoint=first["checkpoint"])
        self.assertEqual(updated["session_id"], first["session_id"])
        self.assertEqual(updated["movements"], [])
        self.assertEqual(updated["events"], [])
        for key in ("counts", "crossing_counts", "movement_counts"):
            self.assertEqual(updated[key]["LV"], 0)
            self.assertEqual(updated[key]["UNKNOWN"], 1)
        self.assertEqual(updated["checkpoint"]["coverage_support"], [[1, None]])

    def test_changing_scene_starts_a_fresh_session_and_resets_the_sampling_clock(self):
        fixture_one = self.new_engine()
        first = self.run_segment(fixture_one, 8)
        second = self.run_segment(fixture_one, 8, seq=1, profile="dense")
        self.assertEqual(second["session_break"], "geometry")
        self.assertNotEqual(second["session_id"], first["session_id"])
        self.assertEqual(first["uvh_samples"], second["uvh_samples"])
        self.assertEqual(first["checkpoint"]["coverage_support"], second["checkpoint"]["coverage_support"])


if __name__ == "__main__":
    unittest.main()
