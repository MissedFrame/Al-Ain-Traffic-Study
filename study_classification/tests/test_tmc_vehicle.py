"""Draft vehicle proposals must preserve the underlying ITC abstention."""

import unittest

from study_classification.itc import detail
from study_classification.tmc_vehicle import TrackEvidence, apply_route_evidence, apply_vehicle_evidence


def snapshot(votes=None, **changes):
    if votes is None:
        votes = {"Sedan": 7, "SUV": 1, "Hatchback": 2, "MUV": 1}
    support = sum(votes.get(k, 0) for k in ("Sedan", "SUV", "Hatchback"))
    return (
        dict(
            label="car",
            study_class="LV",
            reason="consistent_track_votes",
            supporting_views=support,
            **detail("LV", support, votes),
        )
        | changes
    )


def propose(*snapshots, **changes):
    evidence = TrackEvidence()
    for row in snapshots:
        evidence.observe(row)
    event = (
        dict(
            kind="movement",
            decision="pending",
            vehicle_class="UNKNOWN",
            class_revision=0,
            class_conflict=True,
            broad_class="LV",
            unstable=False,
        )
        | changes
    )
    apply_vehicle_evidence(event, evidence)
    return event


class TmcVehicleTests(unittest.TestCase):
    def test_proposal_keeps_the_conflict_and_original_votes(self):
        row = snapshot()
        event = propose(row)
        self.assertEqual(row["itc_auto"], "UNKNOWN")
        self.assertEqual(event["field_vehicle_class"], "UNKNOWN")
        self.assertEqual(event["class_native_votes"], row["native_votes"])
        self.assertEqual(event["class_method"], "uvh_passenger_consensus_v1")
        self.assertEqual(event["vehicle_class"], event["class_proposal"])
        self.assertEqual(event["vehicle_class"], "CAR")
        self.assertEqual((event["class_support"], event["class_views"]), (10, 11))
        self.assertEqual(event["decision"], "pending")
        self.assertTrue(event["class_conflict"])

    def test_cumulative_snapshots_never_multiply_votes(self):
        early = snapshot({"SUV": 6, "Two-wheeler": 1})
        later = snapshot({"SUV": 18, "Two-wheeler": 2})
        self.assertEqual(propose(early, early)["vehicle_class"], "UNKNOWN")
        self.assertEqual(propose(early, later)["class_views"], 20)
        self.assertEqual(propose(later, early)["vehicle_class"], "UNKNOWN")

    def test_high_share_cannot_disprove_a_pickup_van_or_bus(self):
        for label in ("LCV", "Van", "Truck", "Bus", "Minibus", "Tempo-traveller", "MUV", "new_type"):
            with self.subTest(label=label):
                row = snapshot({"SUV": 100, label: 1})
                self.assertEqual(propose(row)["vehicle_class"], "UNKNOWN")
                self.assertEqual(propose(row, snapshot())["vehicle_class"], "UNKNOWN")

    def test_no_support_or_ambiguous_votes_remain_unknown(self):
        for votes in (
            {},
            {"Sedan": 9, "Three-wheeler": 1},
            {"Sedan": 17, "Two-wheeler": 2},
            {"Sedan": 100, "MUV": 2},
            {"Sedan": 5, "Three-wheeler": 3},
            {"Sedan": 100},  # The field conflict must come from the mixed native votes.
        ):
            with self.subTest(votes=votes):
                self.assertEqual(propose(snapshot(votes))["vehicle_class"], "UNKNOWN")
        self.assertEqual(propose(snapshot(supporting_views=4))["vehicle_class"], "UNKNOWN")

    def test_manual_labels_legacy_evidence_and_unstable_tracks_are_never_reclassified(self):
        for change in (
            {"class_revision": 1},  # The reviewer explicitly chose UNKNOWN.
            {"vehicle_class": "BUS"},
            {"broad_class": "HV"},
            {"class_conflict": False},
            {"unstable": True},
            {"kind": "exception"},
            {"decision": "accept"},
            {"decision": "reject"},
        ):
            with self.subTest(change=change):
                self.assertNotIn("class_method", propose(snapshot(), **change))
        for change in (
            {"label": "truck"},
            {"label_consistent": False},
            {"study_class": "MC"},
            {"reason": "conflicting_study_classes"},
            {"native_votes": None},
        ):
            with self.subTest(change=change):
                self.assertNotIn("class_method", propose(snapshot(**change), snapshot()))

    def test_separate_review_conflict_is_sticky(self):
        evidence = TrackEvidence()
        evidence.observe(snapshot(), review_conflict=True)
        evidence.observe(snapshot())
        event = propose()
        apply_vehicle_evidence(event, evidence)
        self.assertEqual(event["vehicle_class"], "UNKNOWN")


class RouteConsensusTests(unittest.TestCase):
    def setUp(self):
        self.event = dict(
            propose(),
            session_id="s",
            route_id="west",
            track_id=1,
            entry_box=[0.25, 0.25, 0.35, 0.35],
            exit_box=[0.4, 0.45, 0.6, 0.65],
        )
        self.refs = [
            dict(self.event, track_id=i, vehicle_class="CAR", class_conflict=False) for i in range(2, 12)
        ]
        self.trusted = {("s", i) for i in range(2, 12)}

    def run_case(self, *rows, refs=None, **edits):
        evidence = TrackEvidence()
        for row in rows or [snapshot({"Hatchback": 6, "Two-wheeler": 3})]:
            evidence.observe(row)
        target = self.event | edits
        apply_vehicle_evidence(target, evidence)
        before = dict(target)
        apply_route_evidence(
            [target, *(self.refs if refs is None else refs)], {("s", 1): evidence}, self.trusted
        )
        return before, target

    def test_requires_both_gate_profiles_and_preserves_abstention(self):
        before, event = self.run_case()
        self.assertEqual(before["vehicle_class"], "UNKNOWN")
        self.assertEqual(event["vehicle_class"], "CAR")
        self.assertEqual(event["class_method"], "uvh_route_consensus_v2")
        self.assertEqual(event["field_vehicle_class"], "UNKNOWN")
        self.assertEqual(event["class_support"], 6)
        self.assertEqual(event["class_views"], 9)
        self.assertEqual(event["class_peer_count"], 10)
        self.assertTrue(event["class_conflict"])
        self.assertEqual(event["decision"], "pending")
        self.assertIn("Two-wheeler", event["class_native_votes"])

    def test_missing_or_wrong_size_and_unstable_movements_abstain(self):
        for edits in (
            dict(entry_box=None),
            dict(exit_box=None),
            dict(exit_box=[0.48, 0.45, 0.52, 0.65]),
            dict(entry_box=[0.235, 0.27, 0.365, 0.35]),
            dict(entry_box=[0, 0.15, 0.6, 0.35]),
            dict(unstable=True),
            dict(class_revision=2),
            dict(class_conflict=False),
            dict(decision="reject"),
            dict(recovered="entry"),
            dict(kind="exception"),
            dict(recovery={"exit_track_id": 9}),
        ):
            with self.subTest(edits=edits):
                before, event = self.run_case(**edits)
                self.assertEqual(event, before)

    def test_wrong_session_route_or_repeated_id_cannot_supply_peers(self):
        for edit in (
            dict(session_id="x"),
            dict(route_id="east"),
            dict(track_id=10),
            dict(class_revision=1),
            dict(unstable=True),
            dict(class_proposal="CAR"),
            dict(class_conflict=True),
            dict(entry_box=[0.45, 0.25, 0.55, 0.35]),
            dict(exit_box=[0.4, 0.15, 0.6, 0.35]),
            dict(vehicle_class="BUS"),
            dict(track_id=99),
        ):
            with self.subTest(edit=edit):
                refs = self.refs[:-1] + [self.refs[-1] | edit]
                self.assertEqual(self.run_case(refs=refs)[1]["vehicle_class"], "UNKNOWN")
        self.assertEqual(self.run_case(refs=[])[1]["vehicle_class"], "UNKNOWN")
        # Same ID after a gap, even with a different route.
        refs = self.refs + [dict(self.event, kind="exception", reason="observation_gap")]
        self.assertEqual(self.run_case(refs=refs)[1]["vehicle_class"], "UNKNOWN")

    def test_heterogeneous_car_cluster_and_insufficient_votes_abstain(self):
        refs = [dict(r, exit_box=[0.45, 0.55, 0.55, 0.65]) for r in self.refs[:3]] + self.refs[3:]
        self.assertEqual(self.run_case(refs=refs)[1]["vehicle_class"], "UNKNOWN")
        for votes in (
            {"Hatchback": 3, "Two-wheeler": 1},
            {"Hatchback": 5, "Three-wheeler": 3},
            {"Hatchback": 20, "Three-wheeler": 4},
            {"SUV": 6, "Three-wheeler": 2},
            {"Sedan": 6, "Two-wheeler": 1, "Van": 1},
            {"Sedan": 7, "Tempo-traveller": 1},
            {"Sedan": 4, "Two-wheeler": 1, "MUV": 1},
        ):
            with self.subTest(votes=votes):
                self.assertEqual(self.run_case(snapshot(votes))[1]["vehicle_class"], "UNKNOWN")

    def test_conflicting_or_replaced_snapshot_cannot_smuggle_stale_votes(self):
        good = snapshot({"Hatchback": 5, "Three-wheeler": 1})
        self.assertEqual(self.run_case(good, good)[1]["class_views"], 6)
        for bad in (snapshot(label_consistent=False), snapshot({"Van": 3}), snapshot({"Hatchback": 3})):
            self.assertEqual(self.run_case(good, bad)[1]["vehicle_class"], "UNKNOWN")
        self.assertEqual(self.run_case(snapshot({"Van": 3}), good)[1]["vehicle_class"], "UNKNOWN")
