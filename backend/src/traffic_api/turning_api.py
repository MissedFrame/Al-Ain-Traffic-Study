"""Local, prospective turning configuration and provisional movement queries."""
from __future__ import annotations

import copy
from datetime import date as CalendarDate, datetime, timezone
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator
from sqlalchemy import Integer, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from traffic_api.models import Camera, TurningConfiguration, TurningCoverageBucket, TurningEvent, Site
from traffic_api.turning_engine import config_sha256, validate_config
from traffic_api.turning_intervals import LABELS, build_intervals, day_bounds

Coordinate = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


class Approach(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    key: Literal['north','east','south','west']
    label: str = Field(min_length=1, max_length=80)
    start: tuple[Coordinate, Coordinate]
    end: tuple[Coordinate, Coordinate]
    enter_direction: Literal['negative_to_positive','positive_to_negative']


class Route(BaseModel):
    model_config = ConfigDict(extra='forbid')
    from_approach: Literal['north','east','south','west']
    to_approach: Literal['north','east','south','west']
    turn: Literal['left','through','right']


class PeakPeriod(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start: str = Field(pattern=r'^([01][0-9]|2[0-3]):[0-5][0-9]$')
    end: str = Field(pattern=r'^(?:([01][0-9]|2[0-3]):[0-5][0-9]|24:00)$')


class PeakPeriods(BaseModel):
    model_config = ConfigDict(extra='forbid')
    am: PeakPeriod
    pm: PeakPeriod


class ConfigurationCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)
    approaches: list[Approach] = Field(min_length=2, max_length=4)
    routes: list[Route] = Field(min_length=1, max_length=12)
    deadband: float = Field(default=0.01, strict=True, allow_inf_nan=False)
    stable_observations: int = Field(default=2, strict=True)
    max_gap_seconds: float = Field(default=0.5, strict=True, allow_inf_nan=False)
    max_traversal_seconds: float = Field(default=120.0, strict=True, ge=1, le=600, allow_inf_nan=False)
    peak_periods: PeakPeriods = Field(default_factory=lambda:PeakPeriods(
        am=PeakPeriod(start='07:00', end='09:00'), pm=PeakPeriod(start='16:00', end='19:00')))
    peak_step_minutes: StrictInt = 15

    @field_validator('peak_step_minutes')
    @classmethod
    def supported_step(cls, value):
        if value not in (15, 60):
            raise ValueError('Peak stepping must be explicitly 15 or 60 minutes')
        return value


class ConfigurationEnabled(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool


def configuration_dict(line: TurningConfiguration) -> dict:
    return {'id':str(line.id), 'camera_id':str(line.camera_id), 'name':line.name,
            'version':line.version, 'enabled':line.enabled, 'config':copy.deepcopy(line.config),
            'config_sha256':line.config_sha256}


class NoStoreRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()
        async def handler(request):
            try:
                response = await original(request)
            except HTTPException as error:
                error.headers = {**(error.headers or {}), 'Cache-Control':'no-store'}
                raise
            except RequestValidationError as error:
                return JSONResponse(status_code=422, content={'detail':jsonable_encoder(error.errors())},
                                    headers={'Cache-Control':'no-store'})
            response.headers['Cache-Control'] = 'no-store'
            return response
        return handler


def create_turning_router(*, session_factory, require_control, action_lock, pipeline_running):
    router = APIRouter(prefix='/api', tags=['turning'], route_class=NoStoreRoute)

    def stopped():
        try:
            running = bool(pipeline_running())
        except Exception:
            raise HTTPException(503, 'Capture state unavailable') from None
        if running:
            raise HTTPException(409, 'Stop capture and analysis before configuring turning configurations')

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

    @router.get('/cameras/{camera_id}/turning-configurations')
    def list_lines(camera_id: UUID, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with session_factory() as db:
                _, zone = camera_and_zone(db, camera_id)
                lines = db.scalars(select(TurningConfiguration).where(TurningConfiguration.camera_id == camera_id)
                                   .order_by(TurningConfiguration.name, TurningConfiguration.version.desc())).all()
                try:
                    configurable = not bool(pipeline_running())
                except Exception:
                    configurable = False
                return {'camera_id':str(camera_id), 'timezone_name':zone,
                        'items':[configuration_dict(line) for line in lines], 'configurable':configurable}
        except SQLAlchemyError:
            raise HTTPException(503, 'Turning configuration unavailable') from None

    @router.post('/cameras/{camera_id}/turning-configurations', dependencies=[Depends(require_control)], status_code=201)
    def create_line(camera_id: UUID, payload: ConfigurationCreate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with action_lock:
                stopped()
                with session_factory() as db:
                    _, zone = camera_and_zone(db, camera_id, lock=True)
                    values = payload.model_dump(mode='json', exclude={'name'})
                    config = {**values, 'version':1, 'algorithm':'ordered_approaches_v1', 'anchor':'bottom_center',
                              'timezone_name':zone, 'eligible_labels':list(LABELS),
                              'repeat_policy':'every_ordered_pair', 'aggregation_time':'entry'}
                    try:
                        config = validate_config(config)
                    except ValueError as error:
                        raise HTTPException(422, str(error)) from None
                    version = db.scalar(select(func.max(TurningConfiguration.version)).where(
                        TurningConfiguration.camera_id == camera_id, TurningConfiguration.name == payload.name)) or 0
                    db.execute(update(TurningConfiguration).where(
                        TurningConfiguration.camera_id == camera_id, TurningConfiguration.enabled.is_(True)).values(enabled=False))
                    line = TurningConfiguration(camera_id=camera_id, name=payload.name, version=version + 1,
                                        enabled=True, config=config, config_sha256=config_sha256(config))
                    db.add(line)
                    db.flush()
                    result = configuration_dict(line)
                    db.commit()
                    return {'configuration':result}
        except IntegrityError:
            raise HTTPException(409, 'Turning configuration changed; retry') from None
        except SQLAlchemyError:
            raise HTTPException(503, 'Turning configuration unavailable') from None

    @router.post('/turning-configurations/{configuration_id}/enabled', dependencies=[Depends(require_control)])
    def enable_line(configuration_id: UUID, payload: ConfigurationEnabled, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with action_lock:
                stopped()
                with session_factory() as db:
                    line = db.get(TurningConfiguration, configuration_id)
                    if line is None:
                        raise HTTPException(404, 'Turning configuration not found')
                    camera_and_zone(db, line.camera_id, lock=True)
                    db.refresh(line)
                    if payload.enabled:
                        db.execute(update(TurningConfiguration).where(
                            TurningConfiguration.camera_id == line.camera_id,
                            TurningConfiguration.enabled.is_(True), TurningConfiguration.id != configuration_id).values(enabled=False))
                    line.enabled = payload.enabled
                    db.flush()
                    result = configuration_dict(line)
                    db.commit()
                    return {'configuration':result}
        except IntegrityError:
            raise HTTPException(409, 'Turning configuration changed; retry') from None
        except SQLAlchemyError:
            raise HTTPException(503, 'Turning configuration unavailable') from None

    @router.get('/turning-configurations/{configuration_id}/totals')
    def totals(configuration_id: UUID, response: Response, date: CalendarDate | None = Query(default=None)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with session_factory() as db:
                # Set before the first statement so line, events and coverage
                # share a repeatable-read population, including late arrivals.
                db.connection(execution_options={'isolation_level':'REPEATABLE READ'})
                line = db.get(TurningConfiguration, configuration_id)
                if line is None:
                    raise HTTPException(404, 'Turning configuration not found')
                zone = line.config['timezone_name']
                day = date or datetime.now(ZoneInfo(zone)).date()
                try:
                    start, end = day_bounds(day, zone)
                except (ValueError, OverflowError) as error:
                    raise HTTPException(422, str(error)) from None
                as_of = db.scalar(select(func.transaction_timestamp()))
                atom = func.floor(func.extract('epoch', TurningEvent.entered_at - start) / 900).cast(Integer)
                event_rows = db.execute(select(atom, TurningEvent.from_approach, TurningEvent.to_approach, TurningEvent.turn, TurningEvent.observed_label, func.count())
                    .where(TurningEvent.configuration_id == configuration_id, TurningEvent.entered_at >= start, TurningEvent.entered_at < end)
                    .group_by(atom, TurningEvent.from_approach, TurningEvent.to_approach, TurningEvent.turn, TurningEvent.observed_label)).all()
                coverage_atom = func.floor(func.extract('epoch', TurningCoverageBucket.bucket_start - start) / 900).cast(Integer)
                coverage_rows = db.execute(select(coverage_atom, func.sum(TurningCoverageBucket.analysed_frames))
                    .where(TurningCoverageBucket.configuration_id == configuration_id,
                           TurningCoverageBucket.bucket_start >= start, TurningCoverageBucket.bucket_start < end)
                    .group_by(coverage_atom)).all()
                intervals = build_intervals(day, zone, line.config['routes'], event_rows, coverage_rows,
                    peak_periods=line.config['peak_periods'], peak_step_minutes=line.config['peak_step_minutes'])
                return {'configuration':configuration_dict(line), 'date':day.isoformat(), 'timezone_name':zone,
                        'as_of':as_of.astimezone(timezone.utc).isoformat(), 'provisional':True,
                        'aggregation_time':'entry', 'classification':'generic_unvalidated', **intervals}
        except SQLAlchemyError:
            raise HTTPException(503, 'Turning totals unavailable') from None

    return router
