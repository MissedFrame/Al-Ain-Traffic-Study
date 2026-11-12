"""Passage routes: guard tests are DB-free; storage checks require isolated PG."""
from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier, RLock
import unittest
from uuid import UUID, uuid4
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError

from postgres_test_helper import isolated_postgres_schema
from traffic_api.main import require_camera_control
from traffic_api.models import (AnalysisSession, Camera, CountingLine, ModelVersion, PassageCoverageBucket,
                                PassageEvent, Site, VehicleClass, VehicleTrack)
from traffic_api.passage_api import create_passage_router
from traffic_api.passage_intervals import day_bounds


PAYLOAD = {'name':'Test line', 'start':[0.1, 0.5], 'end':[0.9, 0.5],
           'positive_label':'Side 1 to Side 2', 'negative_label':'Side 2 to Side 1'}


def app_for(factory, state):
    app = FastAPI()
    app.include_router(create_passage_router(session_factory=factory, require_control=require_camera_control,
        action_lock=RLock(), pipeline_running=lambda:state['running']))
    return app


class PassageControlGuardTests(unittest.TestCase):
    def test_write_guards_and_running_pipeline_reject_before_any_storage_access(self):
        def no_storage():
            raise AssertionError('A rejected control must not touch storage')
        state = {'running':False}
        app = app_for(no_storage, state)
        routes = [(f'/api/cameras/{uuid4()}/counting-lines', PAYLOAD),
                  (f'/api/counting-lines/{uuid4()}/enabled', {'enabled':True})]
        with TestClient(app, client=('127.0.0.1', 50000)) as local:
            for url, payload in routes:
                self.assertEqual(local.post(url, json=payload, headers={'Origin':'https://untrusted.example'}).status_code, 403)
                self.assertEqual(local.post(url, content='{}', headers={'Content-Type':'text/plain'}).status_code, 415)
                state['running'] = True
                self.assertEqual(local.post(url, json=payload).status_code, 409)
                state['running'] = False
        with TestClient(app, client=('192.0.2.1', 50000)) as remote:
            for url, payload in routes:
                self.assertEqual(remote.post(url, json=payload).status_code, 403)

    def test_invalid_unknown_and_privileged_payload_fields_are_rejected(self):
        def no_storage():
            raise AssertionError('Invalid input must not reach storage')
        with TestClient(app_for(no_storage, {'running':False}), client=('127.0.0.1', 50000)) as client:
            for changes in ({'camera_id':str(uuid4())}, {'timezone_name':'UTC'}, {'eligible_labels':['person']},
                            {'start':[True, 0.5]}, {'start':[0.1]}, {'stable_observations':True},
                            {'positive_label':'x' * 81}, {'negative_label':'x' * 81}):
                self.assertEqual(client.post(f'/api/cameras/{uuid4()}/counting-lines', json={**PAYLOAD, **changes}).status_code, 422)
            self.assertEqual(client.post(f'/api/counting-lines/{uuid4()}/enabled', json={'enabled':'true'}).status_code, 422)


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'explicit isolated PostgreSQL required')
class PassageApiPostgresTests(unittest.TestCase):
    def setUp(self):
        self.scope = isolated_postgres_schema()
        self.schema, self.engine, self.factory = self.scope.__enter__()
        self.addCleanup(self.scope.__exit__, None, None, None)
        self.state = {'running':False}
        self.client = TestClient(app_for(self.factory, self.state), client=('127.0.0.1', 50000))
        self.addCleanup(self.client.close)
        with self.factory() as db:
            site = Site(name='Passage test', timezone_name='Asia/Dubai')
            model = ModelVersion(version='passage-test', weights_ref='fixture', license_id='test', settings={})
            db.add_all([site, model, VehicleClass(code='CAR', label='Car')]); db.flush()
            camera = Camera(site_id=site.id, name='Test', media_path='test')
            db.add(camera); db.flush()
            sid = uuid4()
            now = datetime(2026, 11, 9, tzinfo=timezone.utc)
            db.add(AnalysisSession(id=sid, camera_id=camera.id, model_version_id=model.id, started_at=now)); db.flush()
            track = VehicleTrack(camera_id=camera.id, session_id=sid, source_track_id=1, model_version_id=model.id,
                vehicle_class_code='CAR', observed_label='car', started_at=now, observation_count=3)
            db.add(track); db.commit()
            self.camera_id, self.site_id, self.sid, self.track_id = camera.id, site.id, sid, track.id

    def create_line(self, **changes):
        response = self.client.post(f'/api/cameras/{self.camera_id}/counting-lines', json={**PAYLOAD, **changes})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()['line']

    def event(self, line_id, at, ordinal=1, direction='negative_to_positive', label='car'):
        return PassageEvent(camera_id=self.camera_id, session_id=self.sid, line_id=UUID(str(line_id)),
            track_id=self.track_id, source_track_id=1, crossing_index=ordinal, direction=direction,
            crossed_at=at, frame_before=ordinal * 2, frame_after=ordinal * 2 + 1,
            observed_label=label, context_sha256='a' * 64)

    def test_configuration_versions_are_immutable_atomic_and_timezone_pinned(self):
        first = self.create_line()
        second = self.create_line(start=[0.2, 0.5])
        self.assertEqual((first['version'], second['version']), (1, 2))
        self.assertEqual(first['config']['timezone_name'], 'Asia/Dubai')
        self.assertNotEqual(first['config_sha256'], second['config_sha256'])
        rows = self.client.get(f'/api/cameras/{self.camera_id}/counting-lines').json()['items']
        self.assertEqual([row['enabled'] for row in rows], [True, False])
        enabled = self.client.post(f"/api/counting-lines/{first['id']}/enabled", json={'enabled':True})
        self.assertEqual(enabled.status_code, 200, enabled.text)
        with self.factory() as db:
            self.assertTrue(db.get(CountingLine, UUID(first['id'])).enabled)
            self.assertFalse(db.get(CountingLine, UUID(second['id'])).enabled)
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.get(CountingLine, UUID(first['id'])).config = {**first['config'], 'deadband':0.02}
                    db.flush()
        self.state['running'] = True
        self.assertFalse(self.client.get(f'/api/cameras/{self.camera_id}/counting-lines').json()['configurable'])

    def test_maximum_eight_active_lines_replacement_and_reenable_limit(self):
        lines = [self.create_line(name=f'Line {index}') for index in range(8)]
        ninth = self.client.post(f'/api/cameras/{self.camera_id}/counting-lines', json={**PAYLOAD, 'name':'Ninth'})
        self.assertEqual(ninth.status_code, 409)
        replacement = self.create_line(name='Line 0', deadband=0.02)
        self.assertEqual(replacement['version'], 2)
        self.assertEqual(self.client.post(f"/api/counting-lines/{replacement['id']}/enabled", json={'enabled':False}).status_code, 200)
        self.create_line(name='Ninth')
        self.assertEqual(self.client.post(f"/api/counting-lines/{lines[0]['id']}/enabled", json={'enabled':True}).status_code, 409)

    def test_invalid_geometry_rolls_back_and_keeps_enabled_revision(self):
        first = self.create_line()
        for changes in ({'end':PAYLOAD['start']}, {'deadband':0.5}, {'max_gap_seconds':10.0}, {'stable_observations':1}):
            response = self.client.post(f'/api/cameras/{self.camera_id}/counting-lines', json={**PAYLOAD, **changes})
            self.assertEqual(response.status_code, 422, response.text)
        rows = self.client.get(f'/api/cameras/{self.camera_id}/counting-lines').json()['items']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['id'], first['id'])
        self.assertTrue(rows[0]['enabled'])

    def test_canonical_event_bins_half_open_day_and_late_event_updates(self):
        line = self.create_line()
        start, end = day_bounds(date(2026, 11, 9), 'Asia/Dubai')
        with self.factory() as db:
            db.add_all([self.event(line['id'], start - timedelta(microseconds=1), 1),
                        self.event(line['id'], start, 2),
                        self.event(line['id'], start + timedelta(minutes=15), 3, 'positive_to_negative', 'truck'),
                        self.event(line['id'], end, 4)])
            db.add(PassageCoverageBucket(session_id=self.sid, line_id=UUID(line['id']), bucket_start=start,
                frame_count=10, first_frame_at=start, last_frame_at=start + timedelta(seconds=1)))
            db.commit()
        url = f"/api/counting-lines/{line['id']}/totals?date=2026-11-09"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['totals']['observed_count'], 2)
        self.assertEqual([row['observed_count'] for row in body['intervals_15m'][:2]], [1, 1])
        self.assertEqual(body['daily']['analysed_frames'], 10)
        self.assertEqual(body['daily']['coverage'], 'partial')
        with self.factory() as db:
            db.add(self.event(line['id'], start + timedelta(seconds=1), 5)); db.commit()
        revised = self.client.get(url).json()
        self.assertEqual(revised['totals']['observed_count'], 3)
        self.assertEqual(revised['intervals_15m'][0]['observed_count'], 2)
        for rows in (revised['hourly'], revised['intervals_15m'], [revised['daily']]):
            self.assertEqual(sum(row['observed_count'] for row in rows), 3)

    def test_empty_unknown_coverage_and_default_date_use_pinned_site_zone(self):
        line = self.create_line()
        response = self.client.get(f"/api/counting-lines/{line['id']}/totals?date=2026-11-09")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'no_observations')
        self.assertEqual(response.json()['daily']['coverage'], 'none')
        with self.factory() as db:
            db.get(Site, self.site_id).timezone_name = 'America/New_York'; db.commit()
        with patch('traffic_api.passage_api.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 10, 0, 1, tzinfo=timezone(timedelta(hours=4)))
            body = self.client.get(f"/api/counting-lines/{line['id']}/totals").json()
        self.assertEqual(body['timezone_name'], 'Asia/Dubai')
        self.assertEqual(body['date'], '2026-11-10')
        self.assertEqual(self.client.get(f'/api/counting-lines/{uuid4()}/totals').status_code, 404)

    def test_late_commit_between_queries_does_not_mix_event_and_coverage_snapshots(self):
        line = self.create_line()
        line_id = UUID(line['id'])
        start, _ = day_bounds(date(2026, 11, 9), 'Asia/Dubai')
        with self.factory() as db:
            db.add(self.event(line_id, start, 1))
            db.add(PassageCoverageBucket(session_id=self.sid, line_id=line_id, bucket_start=start,
                frame_count=1, first_frame_at=start, last_frame_at=start))
            db.commit()
        committed = False

        def commit_late(connection, cursor, statement, parameters, context, executemany):
            nonlocal committed
            if not committed and 'FROM passage_events' in statement:
                committed = True
                with self.factory() as other:
                    other.add(self.event(line_id, start + timedelta(seconds=1), 2))
                    coverage = other.get(PassageCoverageBucket, (self.sid, line_id, start))
                    coverage.frame_count = 2
                    coverage.last_frame_at = start + timedelta(seconds=1)
                    other.commit()

        event.listen(self.engine, 'after_cursor_execute', commit_late)
        try:
            response = self.client.get(f"/api/counting-lines/{line_id}/totals?date=2026-11-09")
        finally:
            event.remove(self.engine, 'after_cursor_execute', commit_late)
        self.assertTrue(committed)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['daily']['observed_count'], 1)
        self.assertEqual(response.json()['daily']['analysed_frames'], 1)
        later = self.client.get(f"/api/counting-lines/{line_id}/totals?date=2026-11-09").json()
        self.assertEqual(later['daily']['observed_count'], 2)
        self.assertEqual(later['daily']['analysed_frames'], 2)

    def test_concurrent_independent_control_locks_still_serialize_line_versions_in_database(self):
        barrier = Barrier(2)
        other = TestClient(app_for(self.factory, self.state), client=('127.0.0.1', 50001))
        self.addCleanup(other.close)

        def create(client, x):
            barrier.wait(timeout=5)
            return client.post(f'/api/cameras/{self.camera_id}/counting-lines', json={**PAYLOAD, 'start':[x, 0.5]})

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(create, self.client, 0.1), pool.submit(create, other, 0.2)]
            responses = [future.result(timeout=10) for future in futures]
        self.assertEqual([response.status_code for response in responses], [201, 201], [response.text for response in responses])
        self.assertEqual(sorted(response.json()['line']['version'] for response in responses), [1, 2])
        with self.factory() as db:
            lines = db.scalars(select(CountingLine).where(CountingLine.camera_id == self.camera_id)).all()
            self.assertEqual(len(lines), 2)
            self.assertEqual(sum(line.enabled for line in lines), 1)


if __name__ == '__main__':
    unittest.main()
