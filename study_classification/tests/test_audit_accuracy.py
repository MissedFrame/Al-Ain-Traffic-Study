"""Coverage and bounded pre-copy admission regressions on generated pixels."""
from dataclasses import replace
import time
import unittest
from unittest.mock import patch

import numpy as np

from study_classification.tests import test_pipeline as pipeline_fixtures
from study_classification.tests import test_scheduler as scheduler_fixtures
from study_classification.tests.test_aggregation import token


class AuditAccuracyTests(unittest.TestCase):
    def scheduler(self,adapter=None,**kwargs):
        return scheduler_fixtures.SchedulerTests.make(self,adapter,**kwargs)

    def pipeline(self):
        return pipeline_fixtures.PipelineTests.make(self)

    def retry_busy(self,scheduler,operation,counter='admission_busy_drops'):
        """Retry only legal transient lock contention, never policy rejection."""
        keys=(counter,) if isinstance(counter,str) else counter
        deadline=time.monotonic()+1.
        while True:
            before=sum(scheduler.snapshot().get(key,0) for key in keys)
            result=operation()
            if result or sum(scheduler.snapshot().get(key,0) for key in keys)==before:
                return result
            if time.monotonic()>=deadline:
                self.fail('scheduler stayed busy during test setup')
            time.sleep(.002)

    def observe(self,scheduler,identity):
        return self.retry_busy(scheduler,lambda:scheduler.observe(identity))

    def submit(self,scheduler,identity):
        pixels=scheduler_fixtures.crop()
        return self.retry_busy(scheduler,lambda:scheduler.submit(identity,pixels))

    def budget(self,scheduler,identity=None):
        return self.retry_busy(scheduler,lambda:scheduler.available_crop_bytes(identity),
                               'crop_budget_busy_drops')

    def frame(self,pipeline,image,metadata):
        self.retry_busy(pipeline.scheduler,lambda:pipeline.submit_frame(image,metadata),
                        ('admission_busy_drops','crop_budget_busy_drops'))

    def test_full_job_count_rejects_before_copy_but_allows_pending_replacement(self):
        scheduler,adapter=self.scheduler(scheduler_fixtures.FakeAdapter(block=True))
        self.assertTrue(self.submit(scheduler,token(track=1)))
        self.assertTrue(adapter.entered.wait(1))
        for track in range(2,17):
            self.assertTrue(self.submit(scheduler,token(track=track)))
        self.assertEqual(scheduler.snapshot()['outstanding'],16)
        self.assertGreater(self.budget(scheduler),0)  # Byte room alone is insufficient.
        self.assertEqual(self.budget(scheduler,token(track=17)),0)
        self.assertGreater(self.budget(scheduler,token(frame=2,seconds=1,track=2)),0)
        self.assertEqual(scheduler.snapshot()['owned_bytes'],16*(300+10))

    def test_quality_rejected_track_has_pending_then_unknown_without_inference(self):
        pipeline,adapter=self.pipeline()
        clock=[0.]
        pipeline.scheduler.clock=lambda:clock[0]
        pipeline.scheduler.aggregator.clock=lambda:clock[0]
        pipeline.crop_config=replace(pipeline.crop_config,min_area=20_000)
        image=np.zeros((100,100,3),np.uint8)
        meta=pipeline_fixtures.PipelineTests.metadata(self,pipeline_fixtures.PipelineTests.obj(self))
        self.frame(pipeline,image,meta)
        self.assertEqual(pipeline.snapshot()['quality_rejected'],1)
        pending,=pipeline.poll_results()
        self.assertEqual(pending['assessment_status'],'pending')
        self.assertEqual(pending['evidence_count'],0)
        self.assertEqual(adapter.calls,0)
        self.assertEqual(pipeline.scheduler.snapshot()['owned_bytes'],0)
        clock[0]=6
        unknown,=pipeline.poll_results()
        self.assertEqual(unknown['assessment_status'],'unknown')
        self.assertIsNone(unknown['study_class'])
        self.assertEqual(unknown['evidence_count'],0)

    def test_stop_finalizes_observation_only_pending_track(self):
        scheduler,adapter=self.scheduler()
        self.assertTrue(self.observe(scheduler,token()))
        scheduler.poll_results()
        scheduler.stop()
        event,=scheduler.poll_results()
        self.assertEqual(event['assessment_status'],'unknown')
        self.assertEqual(event['reason'],'stop_cancelled')
        self.assertEqual(adapter.calls,0)
        self.assertEqual(scheduler.snapshot()['owned_bytes'],0)

    def test_expired_observation_and_completed_evidence_skip_pixel_work(self):
        scheduler,adapter=self.scheduler()
        self.assertTrue(self.observe(scheduler,token()))
        self.now=6
        self.assertEqual(self.budget(scheduler,token(1,1)),0)
        self.now=0
        complete,_=self.scheduler()
        for i in range(5):complete.aggregator.consume(token(i,i*.5),(.9,.05,.03,.02))
        self.assertEqual(self.budget(complete,token(6,3)),0)
        self.assertEqual(adapter.calls,0)

    def test_state_cap_and_identity_checks_do_not_allocate_inputs(self):
        scheduler,adapter=self.scheduler()
        self.assertFalse(scheduler.observe(replace(token(),session_id='99999999-9999-4999-8999-999999999999')))
        self.assertEqual(self.budget(scheduler,replace(token(),observed_label='person')),0)
        for track in range(1,513):
            self.assertTrue(self.observe(scheduler,token(track=track)))
        self.assertFalse(self.observe(scheduler,token(track=513)))
        self.assertEqual(scheduler.snapshot()['track_states'],512)
        self.assertEqual(scheduler.snapshot()['owned_bytes'],0)
        self.assertEqual(adapter.calls,0)

    def test_submit_rechecks_policy_after_advisory_preallocation_check(self):
        scheduler,adapter=self.scheduler()
        self.assertTrue(self.observe(scheduler,token()))
        next_token=token(10,3)
        self.assertGreater(self.budget(scheduler,next_token),0)
        for i in range(5):scheduler.aggregator.consume(token(i,i*.5),(.9,.05,.03,.02))
        self.assertFalse(self.submit(scheduler,next_token))
        self.assertEqual(adapter.calls,0)
        self.assertEqual(scheduler.snapshot()['admission_evidence_complete'],1)

    def test_saturated_pipeline_accounts_for_track_without_copying_pixels(self):
        pipeline,adapter=self.pipeline()
        clock=[0.]
        pipeline.scheduler.clock=lambda:clock[0]
        pipeline.scheduler.aggregator.clock=lambda:clock[0]
        self.assertTrue(self.submit(pipeline.scheduler,token(track=1)))
        self.assertTrue(adapter.entered.wait(1))
        for track in range(2,17):
            self.assertTrue(self.submit(pipeline.scheduler,token(track=track)))
        metadata=pipeline_fixtures.PipelineTests.metadata(
            self,pipeline_fixtures.PipelineTests.obj(self,track=17))
        with patch('study_classification.crops.owned_crop_bgr') as copy_crop:
            self.frame(pipeline,np.zeros((100,100,3),np.uint8),metadata)
        copy_crop.assert_not_called()
        self.assertEqual(pipeline.snapshot()['state'],'shadow')
        pending,=[event for event in pipeline.poll_results() if event['source_track_id']==17]
        self.assertEqual(pending['assessment_status'],'pending')
        self.assertEqual(pending['evidence_count'],0)
        clock[0]=6
        unknown,=[event for event in pipeline.poll_results() if event['source_track_id']==17]
        self.assertEqual(unknown['assessment_status'],'unknown')
        self.assertEqual(unknown['evidence_count'],0)
        self.assertEqual(adapter.calls,1)  # Only the deliberately blocked existing job.

    def test_pipeline_deadline_and_complete_evidence_never_copy_pixels(self):
        for complete in (False,True):
            with self.subTest(complete=complete):
                pipeline,adapter=self.pipeline()
                clock=[0.]
                pipeline.scheduler.clock=lambda:clock[0]
                pipeline.scheduler.aggregator.clock=lambda:clock[0]
                self.assertTrue(self.observe(pipeline.scheduler,token()))
                if complete:
                    for i in range(5):
                        pipeline.scheduler.aggregator.consume(token(i,i*.5),(.9,.05,.03,.02))
                else:
                    clock[0]=6
                metadata=pipeline_fixtures.PipelineTests.metadata(
                    self,pipeline_fixtures.PipelineTests.obj(self))
                with patch('study_classification.crops.owned_crop_bgr') as copy_crop:
                    self.frame(pipeline,np.zeros((100,100,3),np.uint8),metadata)
                copy_crop.assert_not_called()
                self.assertEqual(pipeline.snapshot()['state'],'shadow')
                self.assertEqual(pipeline.scheduler.snapshot()['owned_bytes'],0)
                self.assertEqual(adapter.calls,0)
