"""Local, prospective line configuration and provisional passage queries."""
from __future__ import annotations

import copy
from datetime import date as CalendarDate, datetime, timezone
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import Integer, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from traffic_api.models import Camera, CountingLine, PassageCoverageBucket, PassageEvent, Site
from traffic_api.passage_engine import config_sha256, validate_config
from traffic_api.passage_intervals import LABELS, build_intervals, day_bounds

Coordinate = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


class LineCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)
    start: tuple[Coordinate, Coordinate]
    end: tuple[Coordinate, Coordinate]
    deadband: float = Field(default=0.01, strict=True, allow_inf_nan=False)
    stable_observations: int = Field(default=2, strict=True)
    max_gap_seconds: float = Field(default=0.5, strict=True, allow_inf_nan=False)
    positive_label: str = Field(min_length=1, max_length=80)
    negative_label: str = Field(min_length=1, max_length=80)


class LineEnabled(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool


def line_dict(line: CountingLine) -> dict:
    return {'id':str(line.id), 'camera_id':str(line.camera_id), 'name':line.name,
            'version':line.version, 'enabled':line.enabled, 'config':copy.deepcopy(line.config),
            'config_sha256':line.config_sha256}


def create_passage_router(*, session_factory, require_control, action_lock, pipeline_running):
    router = APIRouter(prefix='/api', tags=['passages'])

    def stopped():
        try:
            running = bool(pipeline_running())
        except Exception:
            raise HTTPException(503, 'Capture state unavailable') from None
        if running:
            raise HTTPException(409, 'Stop capture and analysis before configuring counting lines')

    def camera_and_zone(db, camera_id, *, lock=False):
        statement = select(Camera).where(Camera.id == camera_id)
        if lock:
            statement = statement.with_for_update()
        camera = db.scalar(statement)
        if camera is None:
            raise HTTPException(404, 'Camera not found')
        site = db.get(Site, camera.site_id)
        if site is None:
            raise HTTPException(409, 'Camera site is unavailable')
        return camera, site.timezone_name

    def active_other_names(db, camera_id, name):
        return db.scalar(select(func.count()).select_from(CountingLine).where(
            CountingLine.camera_id == camera_id, CountingLine.enabled.is_(True), CountingLine.name != name))

    @router.get('/cameras/{camera_id}/counting-lines')
    def list_lines(camera_id: UUID, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with session_factory() as db:
                _, zone = camera_and_zone(db, camera_id)
                lines = db.scalars(select(CountingLine).where(CountingLine.camera_id == camera_id)
                                   .order_by(CountingLine.name, CountingLine.version.desc())).all()
                try:
                    configurable = not bool(pipeline_running())
                except Exception:
                    configurable = False
                return {'camera_id':str(camera_id), 'timezone_name':zone,
                        'items':[line_dict(line) for line in lines], 'configurable':configurable}
        except SQLAlchemyError:
            raise HTTPException(503, 'Passage configuration unavailable') from None

    @router.post('/cameras/{camera_id}/counting-lines', dependencies=[Depends(require_control)], status_code=201)
    def create_line(camera_id: UUID, payload: LineCreate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with action_lock:
                stopped()
                with session_factory() as db:
                    _, zone = camera_and_zone(db, camera_id, lock=True)
                    config = {'algorithm':'line_crossing_v1', 'anchor':'bottom_center',
                              'start':list(payload.start), 'end':list(payload.end), 'deadband':payload.deadband,
                              'stable_observations':payload.stable_observations, 'max_gap_seconds':payload.max_gap_seconds,
                              'timezone_name':zone, 'positive_label':payload.positive_label,
                              'negative_label':payload.negative_label, 'eligible_labels':list(LABELS),
                              'repeat_policy':'every_stable_crossing'}
                    try:
                        config = validate_config(config)
                    except ValueError as error:
                        raise HTTPException(422, str(error)) from None
                    if active_other_names(db, camera_id, payload.name) >= 8:
                        raise HTTPException(409, 'A camera can have at most eight enabled counting lines')
                    version = db.scalar(select(func.max(CountingLine.version)).where(
                        CountingLine.camera_id == camera_id, CountingLine.name == payload.name)) or 0
                    db.execute(update(CountingLine).where(
                        CountingLine.camera_id == camera_id, CountingLine.name == payload.name,
                        CountingLine.enabled.is_(True)).values(enabled=False))
                    line = CountingLine(camera_id=camera_id, name=payload.name, version=version + 1,
                                        enabled=True, config=config, config_sha256=config_sha256(config))
                    db.add(line)
                    db.flush()
                    result = line_dict(line)
                    db.commit()
                    return {'line':result}
        except IntegrityError:
            raise HTTPException(409, 'Counting line configuration changed; retry') from None
        except SQLAlchemyError:
            raise HTTPException(503, 'Passage configuration unavailable') from None

    @router.post('/counting-lines/{line_id}/enabled', dependencies=[Depends(require_control)])
    def enable_line(line_id: UUID, payload: LineEnabled, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with action_lock:
                stopped()
                with session_factory() as db:
                    line = db.get(CountingLine, line_id)
                    if line is None:
                        raise HTTPException(404, 'Counting line not found')
                    camera_and_zone(db, line.camera_id, lock=True)
                    db.refresh(line)
                    if payload.enabled:
                        if active_other_names(db, line.camera_id, line.name) >= 8:
                            raise HTTPException(409, 'A camera can have at most eight enabled counting lines')
                        db.execute(update(CountingLine).where(
                            CountingLine.camera_id == line.camera_id, CountingLine.name == line.name,
                            CountingLine.enabled.is_(True), CountingLine.id != line_id).values(enabled=False))
                    line.enabled = payload.enabled
                    db.flush()
                    result = line_dict(line)
                    db.commit()
                    return {'line':result}
        except IntegrityError:
            raise HTTPException(409, 'Counting line configuration changed; retry') from None
        except SQLAlchemyError:
            raise HTTPException(503, 'Passage configuration unavailable') from None

    @router.get('/counting-lines/{line_id}/totals')
    def totals(line_id: UUID, response: Response, date: CalendarDate | None = Query(default=None)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with session_factory() as db:
                # Set before the first statement so line, events and coverage
                # share a repeatable-read population, including late arrivals.
                db.connection(execution_options={'isolation_level':'REPEATABLE READ'})
                line = db.get(CountingLine, line_id)
                if line is None:
                    raise HTTPException(404, 'Counting line not found')
                zone = line.config['timezone_name']
                day = date or datetime.now(ZoneInfo(zone)).date()
                try:
                    start, end = day_bounds(day, zone)
                except (ValueError, OverflowError) as error:
                    raise HTTPException(422, str(error)) from None
                as_of = db.scalar(select(func.transaction_timestamp()))
                atom = func.floor(func.extract('epoch', PassageEvent.crossed_at - start) / 900).cast(Integer)
                event_rows = db.execute(select(atom, PassageEvent.direction, PassageEvent.observed_label, func.count())
                    .where(PassageEvent.line_id == line_id, PassageEvent.crossed_at >= start, PassageEvent.crossed_at < end)
                    .group_by(atom, PassageEvent.direction, PassageEvent.observed_label)).all()
                coverage_atom = func.floor(func.extract('epoch', PassageCoverageBucket.bucket_start - start) / 900).cast(Integer)
                coverage_rows = db.execute(select(coverage_atom, func.sum(PassageCoverageBucket.frame_count))
                    .where(PassageCoverageBucket.line_id == line_id,
                           PassageCoverageBucket.bucket_start >= start, PassageCoverageBucket.bucket_start < end)
                    .group_by(coverage_atom)).all()
                intervals = build_intervals(day, zone, event_rows, coverage_rows)
                daily = intervals['daily']
                return {'line':line_dict(line), 'date':day.isoformat(), 'timezone_name':zone,
                        'as_of':as_of.astimezone(timezone.utc).isoformat(),
                        'status':'provisional' if daily['analysed_frames'] or daily['observed_count'] else 'no_observations',
                        'totals':{'observed_count':daily['observed_count'], **daily['directions'], 'by_label':daily['by_label']},
                        **intervals}
        except SQLAlchemyError:
            raise HTTPException(503, 'Passage totals unavailable') from None

    return router
