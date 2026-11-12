from dataclasses import replace
import gc
import threading
import time
import unittest
from uuid import uuid4
import weakref

import numpy as np

from study_classification.aggregation import AggregationPolicy, TrackAggregator
from study_classification.scheduler import Scheduler
from study_classification.tests.test_aggregation import provenance, token


class FakeAdapter:
    def __init__(self, *, block=False, failure=False, output=(.9, .05, .03, .02)):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block, self.failure, self.output = block, failure, output
        self.calls = 0

    def predict(self, crop):
        self.calls += 1
        self.entered.set()
        if self.block:
            if not self.release.wait(3.):
                raise RuntimeError('synthetic test timeout')
        if self.failure:
            raise RuntimeError('synthetic failure')
        return self.output


def crop(size=10):
    value = np.zeros((size, size, 3), np.uint8)
    value.flags.writeable = False
    return value


def wait_for(predicate):
    deadline = time.monotonic()+2.
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.002)
    raise AssertionError('worker did not reach expected state')


class SchedulerTests(unittest.TestCase):
    def make(self, adapter=None, **kwargs):
        self.now = 0.
        adapter = adapter or FakeAdapter()
        agg = TrackAggregator(AggregationPolicy(allow_classification=True, min_confidence=.7),
                               provenance=provenance(), clock=lambda: self.now)
        scheduler = Scheduler(adapter, agg, active_session_id=token().session_id,
            active_bundle_id=token().bundle_id, workspace_bytes=kwargs.pop('workspace_bytes', 10),
            clock=lambda: self.now, **kwargs)
        def cleanup():
            adapter.release.set()
            scheduler.stop(.5)
        self.addCleanup(cleanup)
        return scheduler, adapter

    def submit(self, scheduler, job, pixels=None, **kwargs):
        # Admission deliberately drops on lock contention; retry is test-only.
        pixels = crop() if pixels is None else pixels
        deadline = time.monotonic()+1.
        while time.monotonic() < deadline:
            if scheduler.submit(job, pixels, **kwargs):
                return True
            if scheduler.snapshot().get('admission_busy_drops', 0):
                time.sleep(.002)
            else:
                return False
        return False

    def test_count_cap_includes_inflight_and_submission_never_waits_for_inference(self):
        scheduler, adapter = self.make(FakeAdapter(block=True), max_outstanding=2)
        self.assertTrue(self.submit(scheduler, token(track=1)))
        self.assertTrue(adapter.entered.wait(1.))
        self.assertTrue(self.submit(scheduler, token(track=2)))
        started = time.monotonic()
        self.assertFalse(scheduler.submit(token(track=3), crop()))
        self.assertLess(time.monotonic()-started, .1)
        self.assertEqual(scheduler.snapshot()['outstanding'], 2)
        self.assertEqual(scheduler.snapshot()['peak_outstanding'], 2)

    def test_byte_cap_counts_workspace_and_releases_after_completion(self):
        scheduler, adapter = self.make(FakeAdapter(block=True), max_owned_bytes=620)
        self.assertTrue(self.submit(scheduler, token(track=1)))
        self.assertTrue(adapter.entered.wait(1.))
        self.assertTrue(self.submit(scheduler, token(track=2)))
        self.assertFalse(scheduler.submit(token(track=3), crop()))
        self.assertEqual(scheduler.snapshot()['owned_bytes'], 620)
        adapter.release.set()
        wait_for(lambda: scheduler.snapshot()['owned_bytes'] == 0)
        self.assertEqual(scheduler.snapshot()['peak_owned_bytes'], 620)

    def test_default_caps_are_actual_sixteen_jobs_and_thirty_two_mib(self):
        scheduler, adapter = self.make(FakeAdapter(block=True))
        self.assertTrue(self.submit(scheduler, token(track=1)))
        self.assertTrue(adapter.entered.wait(1.))
        for track in range(2, 17):
            self.assertTrue(self.submit(scheduler, token(track=track)))
        self.assertFalse(scheduler.submit(token(track=17), crop()))
        self.assertEqual(scheduler.snapshot()['outstanding'], 16)
        scheduler.stop(0.)
        adapter.release.set()
        wait_for(lambda: scheduler.snapshot()['owned_bytes'] == 0)
        bounded, blocked = self.make(FakeAdapter(block=True))
        self.assertTrue(self.submit(bounded, token(track=1), crop(2000)))
        self.assertTrue(blocked.entered.wait(1.))
        self.assertTrue(self.submit(bounded, token(track=2), crop(2000)))
        self.assertFalse(bounded.submit(token(track=3), crop(2000)))
        self.assertEqual(bounded.snapshot()['owned_bytes'], 24_000_020)
        self.assertLessEqual(bounded.snapshot()['peak_owned_bytes'], 32*1024*1024)

    def test_replacement_one_pending_per_track_releases_previous_buffer(self):
        scheduler, adapter = self.make(FakeAdapter(block=True))
        self.assertTrue(self.submit(scheduler, token(track=1)))
        self.assertTrue(adapter.entered.wait(1.))
        old = crop()
        reference = weakref.ref(old)
        self.assertTrue(self.submit(scheduler, token(track=2), old, quality_score=1.))
        del old
        self.assertTrue(self.submit(scheduler, token(1, .5, track=2), quality_score=2.))
        gc.collect()
        self.assertIsNone(reference())
        self.assertEqual(scheduler.snapshot()['queued'], 1)
        self.assertEqual(scheduler.snapshot()['replacements'], 1)
        self.assertFalse(scheduler.submit(token(2, 1., track=2), crop(), quality_score=.5))

    def test_busy_lock_is_nonblocking(self):
        scheduler, _ = self.make()
        scheduler._lock.acquire()
        try:
            started = time.monotonic()
            self.assertFalse(scheduler.submit(token(), crop()))
            self.assertLess(time.monotonic()-started, .1)
        finally:
            scheduler._lock.release()

    def test_precopy_budget_reserves_candidate_workspace_without_replacement_credit(self):
        scheduler, adapter = self.make(FakeAdapter(block=True), max_owned_bytes=620)
        self.assertEqual(scheduler.available_crop_bytes(), 610)
        self.assertTrue(self.submit(scheduler, token(track=1)))
        self.assertTrue(adapter.entered.wait(1.))
        self.assertEqual(scheduler.available_crop_bytes(), 300)
        self.assertTrue(self.submit(scheduler, token(track=2)))
        self.assertEqual(scheduler.available_crop_bytes(), 0)
        scheduler.stop(0.)
        self.assertEqual(scheduler.available_crop_bytes(), 0)

    def test_stale_identity_model_taxonomy_and_preprocessing_rejected(self):
        scheduler, _ = self.make(expected_model_version='test-model', expected_taxonomy_version='test-taxonomy')
        for changes in ({'session_id': str(uuid4())}, {'bundle_id': str(uuid4())},
                {'classifier_model_version': 'wrong'}, {'taxonomy_version': 'wrong'},
                {'preprocessing_sha256': 'a'*64}):
            self.assertFalse(scheduler.submit(replace(token(), **changes), crop()))
        self.assertEqual(scheduler.snapshot()['owned_bytes'], 0)

    def test_source_views_and_writable_crops_cannot_transfer_ownership(self):
        scheduler, _ = self.make()
        frame = np.zeros((20, 20, 3), np.uint8)
        for value in (frame, frame[:10, :10], np.zeros((10, 10, 3), np.float32)):
            self.assertFalse(scheduler.submit(token(), value))
        self.assertFalse(scheduler.submit(token(observed_label='bicycle'), crop()))

    def test_not_applicable_is_bounded_metadata_only_with_identity_guards(self):
        scheduler, adapter = self.make(max_results=1)
        for track, label in ((1, 'person'), (2, 'bicycle')):
            self.assertTrue(scheduler.observe_not_applicable(token(track=track, observed_label=label)))
        self.assertFalse(scheduler.observe_not_applicable(token(track=3)))
        self.assertFalse(scheduler.observe_not_applicable(replace(token(observed_label='person'), session_id=str(uuid4()))))
        snapshot = scheduler.snapshot()
        self.assertEqual(snapshot['owned_bytes'], 0)
        self.assertEqual(snapshot['outstanding'], 0)
        self.assertEqual(snapshot['result_count'], 1)
        self.assertEqual(snapshot['not_applicable_observed'], 2)
        self.assertEqual(adapter.calls, 0)
        event, = scheduler.poll_results()
        self.assertEqual(event['assessment_status'], 'not_applicable')
        self.assertIsNone(event['study_class'])
        self.assertIsNone(event['probabilities'])

    def test_inference_exception_and_invalid_vector_release_buffers_and_emit_error(self):
        for adapter in (FakeAdapter(failure=True), FakeAdapter(output=(float('nan'), 0, 0, 1))):
            with self.subTest(adapter=adapter):
                scheduler, _ = self.make(adapter)
                self.assertTrue(self.submit(scheduler, token()))
                wait_for(lambda: adapter.calls and not scheduler.snapshot()['inflight'])
                events = scheduler.poll_results()
                self.assertEqual(events[-1]['assessment_status'], 'error')
                self.assertIsNone(events[-1]['study_class'])
                self.assertEqual(scheduler.snapshot()['owned_bytes'], 0)

    def test_inflight_timeout_uses_source_identity_and_never_publishes_class(self):
        scheduler, adapter = self.make(FakeAdapter(block=True))
        original = token()
        self.assertTrue(self.submit(scheduler, original))
        self.assertTrue(adapter.entered.wait(1.))
        self.now = 6.
        adapter.release.set()
        wait_for(lambda: scheduler.snapshot()['owned_bytes'] == 0)
        event, = scheduler.poll_results()
        self.assertEqual(event['assessment_status'], 'unknown')
        self.assertEqual(event['job_id'], original.job_id)
        self.assertIsNone(event['study_class'])

    def test_queued_timeout_skips_adapter_call(self):
        scheduler, adapter = self.make(FakeAdapter(block=True))
        self.assertTrue(self.submit(scheduler, token(track=1)))
        self.assertTrue(adapter.entered.wait(1.))
        self.assertTrue(self.submit(scheduler, token(track=2)))
        self.now = 6.
        adapter.release.set()
        wait_for(lambda: scheduler.snapshot()['owned_bytes'] == 0)
        self.assertEqual(adapter.calls, 1)
        self.assertEqual(scheduler.snapshot()['job_deadlines'], 2)

    def test_stop_cancels_queue_and_retains_inflight_ownership_until_return(self):
        scheduler, adapter = self.make(FakeAdapter(block=True))
        first = crop()
        reference = weakref.ref(first)
        self.assertTrue(self.submit(scheduler, token(track=1), first))
        del first
        self.assertTrue(adapter.entered.wait(1.))
        self.assertTrue(self.submit(scheduler, token(track=2)))
        snapshot = scheduler.stop(0.)
        self.assertEqual(snapshot['owned_bytes'], 310)
        self.assertTrue(snapshot['draining'])
        self.assertIsNotNone(reference())
        self.assertEqual(snapshot['queued'], 0)
        self.assertFalse(scheduler.submit(token(track=3), crop()))
        adapter.release.set()
        wait_for(lambda: scheduler.snapshot()['owned_bytes'] == 0)
        gc.collect()
        self.assertIsNone(reference())
        self.assertEqual(scheduler.snapshot()['late_after_stop_drops'], 1)
        self.assertTrue(all(event['study_class'] is None for event in scheduler.poll_results()))

    def test_result_queue_bounded_and_expired_metadata_accounted(self):
        scheduler, adapter = self.make(max_results=1)
        for track in (1, 2):
            self.assertTrue(self.submit(scheduler, token(track=track)))
            wait_for(lambda: scheduler.snapshot().get('completed', 0) == track)
        self.assertEqual(scheduler.snapshot()['result_count'], 1)
        self.assertGreater(scheduler.snapshot().get('result_capacity_drops', 0), 0)
        self.now = 20.
        scheduler.poll_results()
        self.assertGreater(scheduler.snapshot().get('result_deadline_drops', 0), 0)


if __name__ == '__main__':
    unittest.main()
