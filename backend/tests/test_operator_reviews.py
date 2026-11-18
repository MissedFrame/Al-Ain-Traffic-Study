"""Actual migrated private-PG review primitive and in-process injectable API.

Requires ROOT's explicit TEST_DATABASE_URL and native1b migration evidence. No
create_all, normal mainapp, worker, media, deletion of prior rows or services.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from threading import Barrier
import unittest
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func, text, inspect, insert, update, delete
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from traffic_api.models import Site, Camera, ModelVersion, VehicleClass, AnalysisSession, VehicleTrack, OperatorReview
from traffic_api.operator_reviews import (ReviewScope, ReviewError, assign_review, get_review_history)
from traffic_api.operator_review_api import create_operator_review_router


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
        ensure_ascii=False, allow_nan=False).encode('utf-8')).hexdigest()


class OperatorReviewRouteOnlyTests(unittest.TestCase):
    def test_unsupported_methods_return405_no_store_without_endpoint_boundaries(self):
        calls = []
        def read():
            calls.append('read'); raise AssertionError('Unsupported method invoked read dependency')
        def control():
            calls.append('control'); raise AssertionError('Unsupported method invoked control dependency')
        def factory():
            calls.append('database'); raise AssertionError('Unsupported method opened a database session')
        def scope():
            calls.append('scope'); raise AssertionError('Unsupported method resolved target scope')
        app = FastAPI()
        app.include_router(create_operator_review_router(session_factory=factory,
            require_read=read, require_control=control, scope_provider=scope))
        url = '/api/prototype/tracks/01234567-89ab-4cde-8fab-0123456789ab/reviews'
        with TestClient(app) as client:
            for method in ('HEAD', 'PATCH'):
                with self.subTest(method=method):
                    response = client.request(method, url)
                    self.assertEqual(response.status_code, 405)
                    self.assertEqual(response.headers['cache-control'], 'no-store')
                    self.assertNotIn(method, [value.strip() for value in response.headers['allow'].split(',')])
                    self.assertEqual(calls, [])


class OperatorReviewPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = os.environ.get('TEST_DATABASE_URL')
        if not url:
            raise RuntimeError('Explicit ROOT-owned native migrated private TEST_DATABASE_URL required; no skip-pass')
        parsed = urlsplit(url)
        if not parsed.scheme.startswith('postgresql') or parsed.hostname != '127.0.0.1' or parsed.port != 55437:
            raise RuntimeError('Review qualification requires the new private loopback55437 target')
        cls.engine = create_engine(url)
        cls.sessions = sessionmaker(bind=cls.engine, expire_on_commit=False)
        try:
            with cls.sessions() as db:
                if db.execute(text('SELECT version_num FROM alembic_version')).scalar_one() != '1b0d83ef5c72':
                    raise AssertionError('Actual root Alembic1b migration required; ORM metadata is not migration proof')
                if db.execute(text('SELECT current_database(),current_user,inet_server_port()')).one() != (
                        parsed.path.lstrip('/'), parsed.username, 55437):
                    raise AssertionError('Private database identity differs from explicit test URL')
                triggers = set(db.execute(text("SELECT tgname FROM pg_trigger WHERE tgrelid='operator_reviews'::regclass AND NOT tgisinternal")).scalars())
                if not {'immutable_operator_reviews', 'coherent_operator_review_target'} <= triggers:
                    raise AssertionError('Native immutable/coherent-target migration triggers are missing')
            names = {item['name'] for item in inspect(cls.engine).get_unique_constraints('operator_reviews')}
            if 'uq_operator_review_track_revision' not in names:
                raise AssertionError('Native track/revision uniqueness missing')
        except Exception:
            cls.engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()  # ROOT retains/removes the disposable DB; no evidence-row cleanup.

    def setUp(self):
        namespace = uuid4().hex
        now = datetime.now(timezone.utc)
        with self.sessions() as db:
            site = Site(name='Operator review fixture '+namespace, timezone_name='Asia/Dubai')
            model = ModelVersion(version='review-fixture-'+namespace, weights_ref='test://no-classifier',
                weights_sha256='a'*64, license_id='test', settings={'synthetic_fixture': True})
            generic = VehicleClass(code='T'+namespace[:22], label='Source fixture '+namespace)
            db.add_all([site, model, generic]); db.flush()
            cameras = [Camera(site_id=site.id, name='Scoped camera '+str(index),
                media_path='review-no-camera-'+uuid4().hex, is_active=False) for index in range(2)]
            db.add_all(cameras); db.flush()
            sessions = [AnalysisSession(camera_id=cameras[index].id, model_version_id=model.id, started_at=now)
                for index in (0, 0, 1)]
            db.add_all(sessions); db.flush()
            tracks = [VehicleTrack(camera_id=cameras[camera].id, session_id=sessions[session].id,
                source_track_id=number, model_version_id=model.id, vehicle_class_code=generic.code,
                observed_label='car', confidence=.75, started_at=now, last_seen_at=now)
                for camera, session, number in ((0, 0, 1), (0, 1, 1), (1, 2, 1), (0, 0, 2))]
            db.add_all(tracks); db.flush()
            self.camera, self.other_camera = cameras[0].id, cameras[1].id
            self.sid, self.other_sid, self.external_sid = [item.id for item in sessions]
            self.track, self.reused_session_track, self.other_camera_track, self.second_track = [item.id for item in tracks]
            self.model = model.id
            db.commit()
        self.scope = ReviewScope(frozenset({self.camera}), frozenset({self.sid}))
        self.all_scope = ReviewScope(frozenset({self.camera, self.other_camera}),
                                    frozenset({self.sid, self.other_sid, self.external_sid}))
        self.db_calls = 0
        self.guard_calls = []

    def history(self, track=None, scope=None, **paging):
        with self.sessions() as db:
            return get_review_history(db, track or self.track, scope or self.scope, **paging)

    def request(self, *, track=None, expected=0, classification='LV', operation=None, **changes):
        target = self.history(track=track, scope=self.all_scope)['target']
        value = {'schema_version': 1, 'operation_id': str(operation or uuid4()), 'expected_revision': expected,
            'target_identity_sha256': target['target_identity_sha256'], 'study_class': classification,
            'actor': 'Synthetic review fixture', 'entry_origin': 'synthetic_fixture',
            'reason': 'Synthetic software mechanics, not human ground truth or model output'}
        value.update(changes)
        return value

    def commit(self, payload, *, track=None, scope=None):
        with self.sessions() as db:
            result = assign_review(db, track or self.track, payload, scope or self.scope)
            db.commit()
            return result

    def count(self, track=None):
        with self.sessions() as db:
            return db.scalar(select(func.count()).select_from(OperatorReview).where(OperatorReview.track_id == (track or self.track)))

    def assert_error(self, status, code, call):
        with self.assertRaises(ReviewError) as caught:
            call()
        self.assertEqual((caught.exception.status_code, caught.exception.code), (status, code))

    def track_json(self):
        with self.sessions() as db:
            return db.execute(text('SELECT to_jsonb(t) FROM vehicle_tracks t WHERE id=:id'), {'id': self.track}).scalar_one()

    def client(self, *, factory=None, scope=None, host='127.0.0.1'):
        @contextmanager
        def counted_factory():
            self.db_calls += 1
            with self.sessions() as db:
                yield db
        # Genuine injected dependency boundary; assembly/hardware authentication is
        # outside this primitive. The tests verify it is respected before DB access.
        def guard(request: Request):
            self.guard_calls.append(request.method)
            if request.client.host != '127.0.0.1' or request.headers.get('origin') not in (
                    None, 'http://127.0.0.1:18086'):
                raise HTTPException(403, 'Injected private-origin guard')
        app = FastAPI()
        app.include_router(create_operator_review_router(session_factory=factory or counted_factory,
            require_read=guard, require_control=guard, scope_provider=lambda: self.scope if scope is None else scope))
        return TestClient(app, client=(host, 55001))

    def test_server_target_identity_and_reused_numeric_ids_stay_in_their_scopes(self):
        before = self.history()
        expected = {'track_id': str(self.track), 'camera_id': str(self.camera), 'session_id': str(self.sid),
                    'source_track_id': 1, 'detector_model_id': str(self.model)}
        self.assertEqual(before['target'], {**expected, 'observed_label': 'car', 'target_identity_sha256': digest(expected)})
        self.assertEqual((before['current_review'], before['head_revision'], before['items']), (None, 0, []))
        payload = self.request()
        self.commit(payload)
        for track in (self.reused_session_track, self.other_camera_track, uuid4()):
            with self.subTest(track=track):
                self.assert_error(404, 'track_not_found', lambda: self.commit(payload, track=track))
        for scope in (ReviewScope(frozenset(), frozenset({self.sid})),
                      ReviewScope(frozenset({self.camera}), frozenset())):
            self.assert_error(404, 'track_not_found', lambda: self.history(scope=scope))
        self.assertEqual(self.history(track=self.reused_session_track, scope=self.all_scope)['head_revision'], 0)
        self.assertEqual(self.history(track=self.other_camera_track, scope=self.all_scope)['head_revision'], 0)
        self.assertEqual(self.count(), 1)

    def test_all_classes_unresolved_reload_and_immutable_provenance_preserve_raw_track(self):
        raw_before = self.track_json()
        for revision, classification in enumerate(('LV', 'MV', 'HV', 'MC', None), 1):
            changes = {} if revision != 2 else {'entry_origin': 'automated_walkthrough', 'actor': 'Automated prototype walkthrough'}
            payload = self.request(expected=revision-1, classification=classification, **changes)
            request_before = copy.deepcopy(payload)
            result = self.commit(payload)
            self.assertEqual(payload, request_before)
            self.assertEqual((result['reattached'], result['head_revision']), (False, revision))
            review = result['review']
            self.assertEqual((review['study_class'], review['status']), (classification, 'unresolved' if classification is None else 'assigned'))
            self.assertEqual(review['canonical_request_sha256'], digest({'track_id': str(self.track), **payload}))
            self.assertEqual(review['target_identity_sha256'], payload['target_identity_sha256'])
            self.assertEqual((review['actor'], review['entry_origin'], review['reason']),
                             (payload['actor'], payload['entry_origin'], payload['reason']))
            self.assertEqual((review['test_only'], review['field_accepted'], review['observed_label']), (True, False, 'car'))
            self.assertTrue(review['recorded_at'].endswith('Z'))
            self.assertIsNotNone(datetime.fromisoformat(review['recorded_at'].replace('Z', '+00:00')).utcoffset())
            self.assertEqual(self.history()['current_review'], review)
        self.assertEqual(self.count(), 5)
        self.assertEqual(self.track_json(), raw_before)

    def test_exact_old_operation_reattaches_before_stale_check_without_regressing_head(self):
        original_request = self.request()
        first = self.commit(original_request)
        second = self.commit(self.request(expected=1, classification='MV'))
        retry = self.commit(copy.deepcopy(original_request))
        self.assertEqual(retry, {'review': first['review'], 'reattached': True, 'head_revision': 2})
        self.assertEqual(self.history()['current_review'], second['review'])
        self.assertEqual(self.count(), 2)
        changed = {**original_request, 'reason': 'Different content, same operation'}
        self.assert_error(409, 'review_operation_conflict', lambda: self.commit(changed))
        other = self.request(track=self.second_track, operation=UUID(original_request['operation_id']))
        self.assert_error(409, 'review_operation_conflict', lambda: self.commit(other, track=self.second_track))
        self.assertEqual(self.count(self.second_track), 0)
        self.assertEqual(self.count(), 2)

    def test_stale_revision_identity_mismatch_and_service_rollback_leave_no_audit(self):
        self.assert_error(409, 'review_revision_conflict', lambda: self.commit(self.request(expected=1)))
        self.assert_error(409, 'review_identity_conflict', lambda: self.commit(self.request(target_identity_sha256='f'*64)))
        self.assertEqual(self.count(), 0)
        payload = self.request()
        with self.sessions() as writer:
            pending = assign_review(writer, self.track, payload, self.scope)
            self.assertEqual(pending['review']['review_revision'], 1)
            self.assertTrue(writer.in_transaction())
            self.assertEqual(self.count(), 0)  # Another real transaction cannot see an uncommitted flush.
            writer.rollback()
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.history()['head_revision'], 0)

    def test_concurrent_compare_and_swap_writers_commit_exactly_one_revision(self):
        payloads = [self.request(classification=value) for value in ('LV', 'MV')]
        barrier = Barrier(2)
        def attempt(index):
            with self.sessions() as db:
                barrier.wait(timeout=5)
                try:
                    result = assign_review(db, self.track, payloads[index], self.scope)
                    db.commit(); return ('committed', result)
                except ReviewError as error:
                    db.rollback(); return ('rejected', error.status_code, error.code)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, (0, 1)))
        winners = [item for item in outcomes if item[0] == 'committed']
        self.assertEqual(len(winners), 1)
        self.assertIn(('rejected', 409, 'review_revision_conflict'), outcomes)
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.history()['current_review'], winners[0][1]['review'])

    def test_concurrent_identical_operation_is_one_event_and_one_exact_reattachment(self):
        payload = self.request()
        before = copy.deepcopy(payload)
        barrier = Barrier(2)
        def attempt(_):
            with self.sessions() as db:
                barrier.wait(timeout=5)
                result = assign_review(db, self.track, payload, self.scope)
                db.commit(); return result
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, (0, 1)))
        self.assertCountEqual([item['reattached'] for item in outcomes], [False, True])
        self.assertEqual(outcomes[0]['review'], outcomes[1]['review'])
        self.assertEqual(payload, before)
        self.assertEqual(self.count(), 1)

    def test_history_pages_are_bounded_without_duplicates_and_keep_latest_head(self):
        for revision, classification in enumerate(('LV', 'MV', 'HV', 'MC', None)):
            self.commit(self.request(expected=revision, classification=classification))
        revisions, cursor = [], None
        for expected, next_cursor in (([5, 4], 4), ([3, 2], 2), ([1], None)):
            page = self.history(limit=2, before_revision=cursor)
            self.assertEqual([item['review_revision'] for item in page['items']], expected)
            self.assertEqual((page['head_revision'], page['current_review']['review_revision']), (5, 5))
            self.assertEqual(page['next_before_revision'], next_cursor)
            revisions.extend(expected); cursor = next_cursor
        self.assertEqual(revisions, [5, 4, 3, 2, 1])
        for options in ({'limit': 0}, {'limit': 101}, {'limit': True}, {'before_revision': 0}, {'before_revision': True}):
            self.assert_error(422, 'invalid_review_request', lambda: self.history(**options))

    def test_native_constraints_target_coherence_and_immutable_update_delete(self):
        result = self.commit(self.request())
        operation = UUID(result['review']['operation_id'])
        for statement in (update(OperatorReview).where(OperatorReview.operation_id == operation).values(reason='mutation'),
                          delete(OperatorReview).where(OperatorReview.operation_id == operation)):
            with self.sessions() as db, self.assertRaises(DBAPIError):
                db.execute(statement); db.flush()
        with self.sessions() as db:
            stored = db.get(OperatorReview, operation)
            baseline = {column.name: copy.deepcopy(getattr(stored, column.name)) for column in OperatorReview.__table__.columns}
        changes = [
            {'review_revision': 0}, {'schema_version': 2}, {'status': 'assigned', 'study_class': None},
            {'status': 'unresolved', 'study_class': 'LV'}, {'field_accepted': True}, {'test_only': False},
            {'entry_origin': 'automated_walkthrough', 'actor': 'Dare'}, {'canonical_request_sha256': 'A'*64},
            {'target_identity': {'track_id': str(self.track)}},
            {'target_identity': {**baseline['target_identity'], 'camera_id': str(self.other_camera)}},
            {'observed_label': 'truck'},
        ]
        for change in changes:
            values = {**baseline, 'operation_id': uuid4(), 'review_revision': 2, **change}
            with self.subTest(change=change), self.sessions() as db, self.assertRaises(DBAPIError):
                db.execute(insert(OperatorReview), values); db.flush()
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.history()['current_review'], result['review'])

    def test_http_save_reload_correction_retry_scope_and_error_contracts(self):
        payload = self.request(entry_origin='automated_walkthrough', actor='Automated prototype walkthrough')
        url = '/api/prototype/tracks/'+str(self.track)+'/reviews'
        with self.client() as client:
            first = client.post(url, json=payload)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.headers['cache-control'], 'no-store')
            self.assertEqual(client.get(url).json()['current_review'], first.json()['review'])
            corrected = client.post(url, json=self.request(expected=1, classification='MV'))
            self.assertEqual(corrected.status_code, 200, corrected.text)
            replay = client.post(url, json=payload)
            self.assertEqual((replay.json()['reattached'], replay.json()['head_revision']), (True, 2))
            self.assertEqual(replay.json()['review'], first.json()['review'])
            self.assertEqual(client.get(url).json()['current_review'], corrected.json()['review'])
            stale = client.post(url, json=self.request(expected=1))
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.json(), {'detail': {'code': 'review_revision_conflict'}})
            self.assertEqual(stale.headers['cache-control'], 'no-store')
            outside = '/api/prototype/tracks/'+str(self.reused_session_track)+'/reviews'
            response = client.post(outside, json=payload)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {'detail': {'code': 'track_not_found'}})
            self.assertEqual(client.get(url+'?limit=101').status_code, 422)
            self.assertEqual(client.get('/api/prototype/tracks/not-a-uuid/reviews').status_code, 422)
        self.assertEqual(self.count(), 2)

    def test_http_injected_guards_media_type_malformed_and_sanitized_storage_failure(self):
        url = '/api/prototype/tracks/'+str(self.track)+'/reviews'
        with self.client() as client:
            for method in ('get', 'post'):
                kwargs = {'headers': {'Origin': 'https://untrusted.invalid'}}
                if method == 'post': kwargs['json'] = self.request()
                response = getattr(client, method)(url, **kwargs)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertEqual(self.db_calls, 0)
            valid_text = json.dumps(self.request())
            duplicate = valid_text[:-1] + ',"schema_version":1}'
            bad_bodies = [(valid_text, 'text/plain'), (duplicate, 'application/json'),
                          ('{"schema_version":NaN}', 'application/json'), ('[]', 'application/json'),
                          (' '*16385+valid_text, 'application/json')]
            for body, kind in bad_bodies:
                response = client.post(url, content=body, headers={'Content-Type': kind})
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json(), {'detail': {'code': 'invalid_review_request'}})
                self.assertEqual(response.headers['cache-control'], 'no-store')
        with self.client(host='192.0.2.1') as remote:
            self.assertEqual(remote.get(url).status_code, 403)
        def unavailable():
            raise OSError('PRIVATE_STORAGE_SENTINEL must never be exposed')
        with self.client(factory=unavailable) as client:
            for response in (client.get(url), client.post(url, json=self.request())):
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {'detail': {'code': 'review_storage_unavailable'}})
                self.assertNotIn('PRIVATE_STORAGE_SENTINEL', response.text)
                self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(self.count(), 0)


if __name__ == '__main__':
    unittest.main()
