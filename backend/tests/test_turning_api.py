"""Turning HTTP guards and opt-in private-schema PostgreSQL integration."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import os
from threading import Barrier, RLock
import unittest
from uuid import UUID, uuid4
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, select, update
from sqlalchemy.exc import DBAPIError, OperationalError

from postgres_test_helper import isolated_postgres_schema
from traffic_api.main import require_camera_control
from traffic_api.models import (AnalysisSession, Camera, ModelVersion, Site, TurningConfiguration,
    TurningCoverageBucket, TurningEvent, TurningSession, TurningTrackState, VehicleClass, VehicleTrack)
from traffic_api.turning_api import ConfigurationCreate, create_turning_router
from traffic_api.turning_intervals import day_bounds

PAYLOAD = {'name':'Test junction', 'peak_step_minutes':15,
    'approaches':[{'key':'north','label':'North road','start':[0.2,0.2],'end':[0.8,0.2],'enter_direction':'negative_to_positive'},
                  {'key':'south','label':'South road','start':[0.2,0.8],'end':[0.8,0.8],'enter_direction':'positive_to_negative'}],
    'routes':[{'from_approach':'north','to_approach':'south','turn':'through'}]}


def app_for(factory, state, running=None):
    app = FastAPI()
    app.include_router(create_turning_router(session_factory=factory, require_control=require_camera_control,
        action_lock=RLock(), pipeline_running=running or (lambda:state['running'])))
    return app


def seed(factory):
    with factory() as db:
        site = Site(name='Turning test site', timezone_name='Asia/Dubai')
        model = ModelVersion(version='turning-test', weights_ref='fixture', license_id='test', settings={})
        db.add_all([site, model, VehicleClass(code='TURNING_TEST', label='Turning fixture')]); db.flush()
        camera = Camera(site_id=site.id, name='Fixture inactive', media_path='turning-fixture', is_active=False)
        other = Camera(site_id=site.id, name='Fixture other', media_path='turning-fixture-other')
        db.add_all([camera, other]); db.flush()
        sid = uuid4(); now = datetime(2026,11,10,tzinfo=timezone.utc)
        db.add(AnalysisSession(id=sid,camera_id=camera.id,model_version_id=model.id,started_at=now));db.flush()
        track = VehicleTrack(camera_id=camera.id, session_id=sid, source_track_id=1, model_version_id=model.id,
            vehicle_class_code='TURNING_TEST', observed_label='car', started_at=now, observation_count=3)
        db.add(track); db.commit()
        return {'camera_id':camera.id, 'other_camera_id':other.id, 'site_id':site.id, 'sid':sid, 'track_id':track.id, 'model_id':model.id}


class TurningControlTests(unittest.TestCase):
    def test_peak_period_end_accepts_midnight_without_accepting_invalid_24_hours(self):
        payload={**PAYLOAD,'peak_periods':{'am':{'start':'07:00','end':'09:00'},
                                        'pm':{'start':'22:00','end':'24:00'}}}
        self.assertEqual(ConfigurationCreate.model_validate(payload).peak_periods.pm.end,'24:00')
        payload['peak_periods']['pm']['end']='24:15'
        with self.assertRaises(ValueError):ConfigurationCreate.model_validate(payload)

    def test_local_origin_media_and_stopped_guards_before_storage(self):
        def no_storage(): raise AssertionError('Rejected request reached storage')
        state={'running':False}
        app=app_for(no_storage,state)
        routes=[(f'/api/cameras/{uuid4()}/turning-configurations',PAYLOAD),
                (f'/api/turning-configurations/{uuid4()}/enabled',{'enabled':True})]
        with TestClient(app,client=('127.0.0.1',50000)) as client:
            for url,payload in routes:
                for response in (client.post(url,json=payload,headers={'Origin':'https://untrusted.example'}),
                                 client.post(url,content='{}',headers={'Content-Type':'text/plain'})):
                    self.assertIn(response.status_code,(403,415));self.assertEqual(response.headers['cache-control'],'no-store')
                state['running']=True
                self.assertEqual(client.post(url,json=payload).status_code,409)
                state['running']=False
        with TestClient(app,client=('192.0.2.1',50000)) as client:
            self.assertEqual(client.post(routes[0][0],json=PAYLOAD).status_code,403)

    def test_strict_required_policy_unknown_privileged_and_oversized_fields(self):
        def no_storage():raise AssertionError('Invalid request reached storage')
        with TestClient(app_for(no_storage,{'running':False}),client=('127.0.0.1',50000)) as client:
            cases=[{**PAYLOAD,'peak_step_minutes':v} for v in (True,False,30,15.0,'15')]
            self.assertEqual(ConfigurationCreate.model_validate({k:v for k,v in PAYLOAD.items() if k!='peak_step_minutes'}).peak_step_minutes,15)
            cases.extend({**PAYLOAD,**change} for change in ({'timezone_name':'UTC'},{'eligible_labels':['person']},
                {'camera_id':str(uuid4())},{'name':'x'*121},{'stable_observations':True},{'max_traversal_seconds':True},
                {'approaches':[{**a,'label':'x'*81} for a in PAYLOAD['approaches']]}))
            for payload in cases:
                response=client.post(f'/api/cameras/{uuid4()}/turning-configurations',json=payload)
                self.assertEqual(response.status_code,422,response.text)
                self.assertEqual(response.headers['cache-control'],'no-store')
            self.assertEqual(client.post(f'/api/turning-configurations/{uuid4()}/enabled',json={'enabled':'true'}).status_code,422)

    def test_unavailable_pipeline_state_fails_closed(self):
        def unavailable():raise RuntimeError('secret')
        def no_storage():raise AssertionError('Invalid request reached storage')
        with TestClient(app_for(no_storage,{},unavailable),client=('127.0.0.1',50000)) as client:
            response=client.post(f'/api/cameras/{uuid4()}/turning-configurations',json=PAYLOAD)
            self.assertEqual(response.status_code,503)
            self.assertNotIn('secret',response.text)


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'),'explicit isolated PostgreSQL required')
class TurningApiPostgresTests(unittest.TestCase):
    def setUp(self):
        self.scope=isolated_postgres_schema();self.schema,self.engine,self.factory=self.scope.__enter__()
        self.addCleanup(self.scope.__exit__,None,None,None)
        self.ids=seed(self.factory);self.state={'running':False}
        self.client=TestClient(app_for(self.factory,self.state),client=('127.0.0.1',50000));self.addCleanup(self.client.close)

    def create_config(self, **changes):
        response=self.client.post(f"/api/cameras/{self.ids['camera_id']}/turning-configurations",json={**PAYLOAD,**changes})
        self.assertEqual(response.status_code,201,response.text)
        self.assertEqual(response.headers['cache-control'],'no-store')
        return response.json()['configuration']

    def pin(self, config):
        with self.factory() as db:
            db.add(TurningSession(session_id=self.ids['sid'],camera_id=self.ids['camera_id'],configuration_id=UUID(config['id']),
                config=config['config'],config_sha256=config['config_sha256'],timezone_name='Asia/Dubai'));db.commit()

    def movement(self, config, at, ordinal=1, **changes):
        values=dict(camera_id=self.ids['camera_id'],session_id=self.ids['sid'],configuration_id=UUID(config['id']),
            track_id=self.ids['track_id'],source_track_id=1,occurrence_index=ordinal,from_approach='north',to_approach='south',turn='through',
            observed_label='car',entered_at=at,exited_at=at+timedelta(seconds=1),entry_frame_before=ordinal*4,
            entry_frame_after=ordinal*4+1,exit_frame_before=ordinal*4+2,exit_frame_after=ordinal*4+3,config_sha256=config['config_sha256'])
        return TurningEvent(**(values|changes))

    def test_inactive_camera_configs_replace_across_names_and_pin_timezone(self):
        first=self.create_config();second=self.create_config(name='Other geometry',peak_step_minutes=60)
        third=self.create_config()
        self.assertEqual((first['version'],second['version'],third['version']),(1,1,2))
        response=self.client.get(f"/api/cameras/{self.ids['camera_id']}/turning-configurations")
        self.assertEqual(sum(c['enabled'] for c in response.json()['items']),1)
        enabled=self.client.post(f"/api/turning-configurations/{first['id']}/enabled",json={'enabled':True})
        self.assertEqual(enabled.status_code,200,enabled.text)
        with self.factory() as db:
            self.assertTrue(db.get(TurningConfiguration,UUID(first['id'])).enabled)
            self.assertFalse(db.get(TurningConfiguration,UUID(third['id'])).enabled)
            self.assertFalse(db.get(Camera,self.ids['camera_id']).is_active)
            db.get(Site,self.ids['site_id']).timezone_name='America/New_York';db.commit()
        body=self.client.get(f"/api/turning-configurations/{first['id']}/totals?date=2026-11-10").json()
        self.assertEqual(body['timezone_name'],'Asia/Dubai')
        self.assertEqual(body['classification'],'generic_unvalidated')
        self.state['running']=True
        self.assertFalse(self.client.get(f"/api/cameras/{self.ids['camera_id']}/turning-configurations").json()['configurable'])

    def test_semantic_validation_preserves_enabled_revision(self):
        config=self.create_config()
        cases=[{'max_traversal_seconds':0.9},{'max_gap_seconds':10.0},{'stable_observations':1},
            {'routes':[{'from_approach':'north','to_approach':'north','turn':'through'}]},
            {'routes':PAYLOAD['routes']*2},{'deadband':0.5},
            {'peak_periods':{'am':{'start':'09:00','end':'07:00'},'pm':{'start':'16:00','end':'19:00'}}}]
        for changes in cases:
            response=self.client.post(f"/api/cameras/{self.ids['camera_id']}/turning-configurations",json=PAYLOAD|changes)
            self.assertEqual(response.status_code,422,response.text)
        rows=self.client.get(f"/api/cameras/{self.ids['camera_id']}/turning-configurations").json()['items']
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['id'],config['id']);self.assertTrue(rows[0]['enabled'])
        self.assertEqual(self.client.get(f'/api/cameras/{uuid4()}/turning-configurations').status_code,404)
        self.assertEqual(self.client.get(f'/api/turning-configurations/{uuid4()}/totals').status_code,404)
        self.assertEqual(self.client.get(f"/api/turning-configurations/{config['id']}/totals?date=9999-12-31").status_code,422)

    def test_midnight_entry_assignment_half_open_bounds_and_late_revision_reconcile(self):
        config=self.create_config();self.pin(config)
        start,end=day_bounds(date(2026,11,10),'Asia/Dubai')
        with self.factory() as db:
            db.add_all([self.movement(config,start-timedelta(microseconds=1),1),self.movement(config,start,2),
                self.movement(config,end-timedelta(seconds=0.5),3),self.movement(config,end,4)])
            db.add(TurningCoverageBucket(session_id=self.ids['sid'],configuration_id=UUID(config['id']),
                bucket_start=start,camera_id=self.ids['camera_id'],analysed_frames=2));db.commit()
        url=f"/api/turning-configurations/{config['id']}/totals?date=2026-11-10"
        response=self.client.get(url);self.assertEqual(response.status_code,200,response.text)
        result=response.json();self.assertEqual(result['daily']['observed_count'],2)
        self.assertEqual(result['intervals_15m'][95]['observed_count'],1)
        with self.factory() as db:db.add(self.movement(config,start+timedelta(seconds=1),5,observed_label='truck'));db.commit()
        result=self.client.get(url).json()
        self.assertEqual(result['daily']['observed_count'],3)
        for bins in (result['intervals_15m'],result['hourly'],[result['daily']]):
            self.assertEqual(sum(b['observed_count'] for b in bins),3)
            for b in bins:
                self.assertEqual(b['observed_count'],sum(b['by_label'].values()))
                self.assertEqual(b['observed_count'],sum(r['observed_count'] for r in b['routes']))
        self.assertEqual(result['daily']['coverage'],'partial')

    def test_snapshot_does_not_mix_event_and_coverage_during_late_commit(self):
        config=self.create_config();self.pin(config);cid=UUID(config['id']);start,_=day_bounds(date(2026,11,10),'Asia/Dubai')
        with self.factory() as db:
            db.add(self.movement(config,start))
            db.add(TurningCoverageBucket(session_id=self.ids['sid'],configuration_id=cid,bucket_start=start,
                camera_id=self.ids['camera_id'],analysed_frames=1));db.commit()
        committed=False
        def commit_late(connection,cursor,statement,parameters,context,executemany):
            nonlocal committed
            if not committed and 'FROM turning_events' in statement:
                committed=True
                with self.factory() as other:
                    other.add(self.movement(config,start+timedelta(seconds=1),2))
                    other.get(TurningCoverageBucket,(self.ids['sid'],cid,start)).analysed_frames=2;other.commit()
        event.listen(self.engine,'after_cursor_execute',commit_late)
        try:response=self.client.get(f"/api/turning-configurations/{cid}/totals?date=2026-11-10")
        finally:event.remove(self.engine,'after_cursor_execute',commit_late)
        self.assertTrue(committed);self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['daily']['observed_count'],1);self.assertEqual(response.json()['daily']['analysed_frames'],1)
        later=self.client.get(f"/api/turning-configurations/{cid}/totals?date=2026-11-10").json()
        self.assertEqual(later['daily']['observed_count'],2);self.assertEqual(later['daily']['analysed_frames'],2)

    def test_independent_action_locks_still_serialize_camera_revision(self):
        barrier=Barrier(2)
        other=TestClient(app_for(self.factory,self.state),client=('127.0.0.1',50001));self.addCleanup(other.close)
        def create(client,step):
            barrier.wait(timeout=5)
            return client.post(f"/api/cameras/{self.ids['camera_id']}/turning-configurations",json=PAYLOAD|{'peak_step_minutes':step})
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending=[pool.submit(create,self.client,15),pool.submit(create,other,60)]
            results=[future.result(timeout=10) for future in pending]
        self.assertEqual([r.status_code for r in results],[201,201],[r.text for r in results])
        self.assertEqual(sorted(r.json()['configuration']['version'] for r in results),[1,2])
        with self.factory() as db:
            rows=db.scalars(select(TurningConfiguration)).all()
            self.assertEqual(sum(c.enabled for c in rows),1)


if __name__=='__main__':unittest.main()
