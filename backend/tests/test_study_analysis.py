"""Supervisor protocol tests with fake processes; no services or DB writes."""
import threading
import unittest

import test_analysis as fixtures
from study_classification.tests.test_contracts_bundle import token,assessment,provenance


class StudySupervisorTests(unittest.TestCase):
    setUp=fixtures.AnalysisSupervisorTests.setUp
    tearDown=fixtures.AnalysisSupervisorTests.tearDown
    make_supervisor=fixtures.AnalysisSupervisorTests.make_supervisor
    make_job=fixtures.AnalysisSupervisorTests.make_job

    def test_flag_cannot_launch_without_phase5_sink_and_camera(self):
        supervisor=self.make_supervisor(study_enabled=True)
        self.assertFalse(supervisor._study_active)
        self.assertNotIn('--study-classification',supervisor._worker_args(token().session_id))
        health=supervisor.snapshot()['study_classification']
        self.assertEqual(health['state'],'blocked')
        self.assertFalse(health['handoff']['durable'])
        self.assertIsNone(supervisor.snapshot()['pid'])

    def test_interleaved_assessments_do_not_touch_generic_frame_lifecycle(self):
        delivered=threading.Event();events=[];frames=[]
        def consume(value):events.append(value);delivered.set()
        supervisor=self.make_supervisor(assessment_consumer=consume,study_camera_id=token().camera_id,frame_consumer=frames.append)
        process=fixtures.FakeProcess()
        supervisor._process=process;supervisor._session_id=token().session_id
        supervisor._desired_running=True;supervisor._worker_ready=True
        supervisor._study_handoff.reset(token().session_id,token().bundle_id,provenance=provenance())
        try:
            frame=fixtures.AnalysisSupervisorTests.frame_message(token().session_id)
            process.emit(frame);process.emit(assessment());process.emit(assessment())
            process.emit({'type':'status','session_id':token().session_id,'study_classification':{'image':'forbidden'}})
            process.stdout.finish()
            supervisor._read_messages(process,token().session_id)
            self.assertTrue(delivered.wait(1))
            self.assertEqual(len(events),1);self.assertEqual(len(frames),1)
            self.assertEqual(supervisor.snapshot()['frames_processed'],1)
            self.assertEqual(supervisor._last_frame_id,1)
            self.assertEqual(frames[0]['objects'][0]['label'],'car')
            self.assertEqual(supervisor._study_handoff.snapshot()['duplicates'],1)
        finally:supervisor._study_handoff.reset()
