"""Volatile delivery retries and session fencing, with no database or camera."""
import threading
import unittest

from study_classification.handoff import AssessmentHandoff
from study_classification.tests.test_contracts_bundle import assessment,token,provenance


class DurableHandoffTests(unittest.TestCase):
    def bridge(self,consumer,**kwargs):
        bridge=AssessmentHandoff(consumer,camera_id=token().camera_id,persistence_mode=True,**kwargs)
        bridge.reset(token().session_id,token().bundle_id,provenance=provenance())
        self.addCleanup(bridge.reset)
        return bridge

    def test_negative_ack_is_retried_without_claiming_durability(self):
        calls=[]
        def consume(value):
            calls.append(value)
            return len(calls)>=3
        bridge=self.bridge(consume)
        self.assertTrue(bridge.accept(assessment()))
        self.assertTrue(bridge.drain(1))
        self.assertEqual(len(calls),3)
        self.assertEqual(bridge.snapshot()['forwarded'],1)
        self.assertEqual(bridge.snapshot()['retry_attempts'],2)
        self.assertFalse(bridge.snapshot()['durable'])

    def test_reset_preserves_already_accepted_old_context(self):
        entered,release=threading.Event(),threading.Event()
        values=[]
        def consume(value):
            entered.set()
            if not release.wait(1):return False
            values.append(value)
            return True
        bridge=self.bridge(consume)
        self.addCleanup(release.set)
        self.assertTrue(bridge.accept(assessment()))
        self.assertTrue(entered.wait(1))
        self.assertTrue(bridge.accept(assessment(revision=2)))
        bridge.reset()
        self.assertFalse(bridge.accept(assessment(revision=3)))
        release.set()
        self.assertTrue(bridge.drain(1))
        self.assertEqual([v['assessment_revision'] for v in values],[1,2])

    def test_lower_revision_and_changed_duplicate_reach_authoritative_store(self):
        values=[]
        bridge=self.bridge(lambda value:values.append(value))
        self.assertTrue(bridge.accept(assessment(revision=10)))
        self.assertTrue(bridge.accept(assessment(revision=1)))
        changed=assessment(revision=1,reason='different_reason')
        self.assertTrue(bridge.accept(changed))
        self.assertTrue(bridge.drain(1))
        self.assertEqual([v['assessment_revision'] for v in values],[10,1,1])
        self.assertEqual(bridge.snapshot()['duplicate_conflicts'],1)
        self.assertFalse(bridge.accept(changed))

    def test_retry_expiry_is_visible_and_does_not_count_forwarded(self):
        bridge=self.bridge(lambda value:False,retry_seconds=.03)
        self.assertTrue(bridge.accept(assessment()))
        self.assertTrue(bridge.drain(1))
        self.assertEqual(bridge.snapshot()['retry_expired'],1)
        self.assertEqual(bridge.snapshot()['forwarded'],0)
        self.assertEqual(bridge.snapshot()['pending'],0)

    def test_capacity_includes_callback_in_flight(self):
        entered,release=threading.Event(),threading.Event()
        def consume(value):
            entered.set()
            return release.wait(1)
        bridge=self.bridge(consume,max_pending=1)
        self.addCleanup(release.set)
        self.assertTrue(bridge.accept(assessment()))
        self.assertTrue(entered.wait(1))
        self.assertFalse(bridge.accept(assessment(revision=2)))
        self.assertEqual(bridge.snapshot()['queue_dropped'],1)
        release.set()
        self.assertTrue(bridge.drain(1))
