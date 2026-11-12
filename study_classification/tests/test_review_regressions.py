"""Persistent benign regressions for independent review findings."""
from dataclasses import replace
import threading
import unittest
from unittest.mock import patch

from study_classification.aggregation import TrackAggregator,AggregationPolicy
from study_classification.contracts import validate_assessment
from study_classification.handoff import AssessmentHandoff
from study_classification.protocol import ProtocolWriter,MetadataHandoff
from study_classification.tests.test_contracts_bundle import token,assessment,provenance


class ReviewRegressions(unittest.TestCase):
    def test_metadata_lock_contention_preserves_unacknowledged_result(self):
        received=[];writer=ProtocolWriter(received.append);handoff=MetadataHandoff(writer)
        writer._queue_lock.acquire()
        try:self.assertTrue(handoff.offer(assessment()))
        finally:writer._queue_lock.release()
        self.assertEqual(handoff.snapshot()['source_retry_pending'],1)
        handoff.pump();writer.flush()
        self.assertEqual(len(received),1)
        self.assertEqual(handoff.snapshot()['source_retry_dropped'],0)

    def test_retention_eviction_does_not_reset_assessment_revision(self):
        clock=[0.];agg=TrackAggregator(AggregationPolicy(),provenance=provenance(),clock=lambda:clock[0])
        first=agg.observe(token());old_revision=first['assessment_revision']
        clock[0]=61;agg.expire();clock[0]=122;agg.expire()
        newer=agg.observe(replace(token(),source_frame_id=100))
        self.assertGreater(newer['assessment_revision'],old_revision)

    def test_session_reset_between_validation_and_enqueue_rejects_stale_event(self):
        validated,resume=threading.Event(),threading.Event();received=[];accepted=[]
        bridge=AssessmentHandoff(received.append,camera_id=token().camera_id)
        bridge.reset(token().session_id,token().bundle_id,provenance=provenance())
        def pause(value,**kwargs):
            result=validate_assessment(value,**kwargs);validated.set();resume.wait(2);return result
        thread=None
        try:
            with patch('study_classification.handoff.validate_assessment',side_effect=pause):
                thread=threading.Thread(target=lambda:accepted.append(bridge.accept(assessment())))
                thread.start();self.assertTrue(validated.wait(1))
                bridge.reset('99999999-9999-4999-8999-999999999999',token().bundle_id)
                resume.set();thread.join(1)
            self.assertEqual(accepted,[False]);self.assertEqual(received,[])
            self.assertEqual(bridge.snapshot()['stale_dropped'],1)
        finally:
            resume.set();bridge.reset()
            if thread:thread.join(1)
