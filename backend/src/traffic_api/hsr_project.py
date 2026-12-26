"""Private survey plan, site register and Dubai half-open quarter-hour windows."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from study_classification.itc import DETAILED_CLASSES as ITC_CLASSES

from .field_movements import example_geometry
from .field_store import CameraID, FieldConfig, load_config
from .hsr_atc import identifier
from .hsr_od import ODReview, review_index

MAX_PLAN_BYTES = 8 * 1024**2

DUBAI = timezone(timedelta(hours=4))
QUARTER = timedelta(minutes=15)
AREAS = [
    ("ADR Reem Island", 0, 2),
    ("1A1 Jubail Island", 3, 2),
    ("1D1 E12", 4, 0),
    ("1B1 E11 Ash Shahd Street", 2, 1),
    ("1B1 Al Muaskar Street", 2, 0),
    ("1B1 E311 Al Reef", 2, 1),
    ("1B2 E311 at E16", 3, 0),
    ("1B2 E311 at E14", 4, 0),
    ("1B3 E311 at E75", 2, 2),
]
CLASSES = ("LV", "MV", "HV", "MC", "3W", "UNKNOWN")
ATC_CLASSES = tuple(code for code in ITC_CLASSES if code not in ("OTHER", "UNKNOWN"))
ID = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")]


def register():
    for number, (name, links, junctions) in enumerate(AREAS, 1):
        for label, count in (("ATC", links), ("TMC", junctions)):
            for i in range(1, count + 1):
                yield dict(
                    id=f"F{number:02}-{label}-{i}",
                    name=f"{name} {label} {i}",
                    kind="OD" if number == 9 and label == "TMC" else label,
                )


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class ClockCheck(Strict):
    camera_id: CameraID
    sync_checked_at: str = Field(min_length=1, max_length=48)
    clock_offset_ms: int = Field(ge=-86400000, le=86400000)
    sync_uncertainty_ms: int = Field(ge=0, le=10000)
    reference: str = Field(min_length=1, max_length=120)

    @model_validator(mode="after")
    def validate_observation(self):
        stamp = datetime.fromisoformat(self.sync_checked_at)
        if stamp.utcoffset() is None or not 2 <= stamp.year <= 9998:
            raise ValueError("Provide a dated clock measurement with an explicit time zone.")
        if identifier(self.reference) != self.reference or "://" in self.reference or "@" in self.reference:
            raise ValueError("Provide a field log reference without credentials.")
        return self


def capture_margins(spec):
    """Seconds before and after an exit-counting window, including recorder startup."""
    return (spec.movement or {}).get("max_travel_seconds", 120) + 30, 30


@dataclass(frozen=True)
class ClockWindow:
    start: datetime
    end: datetime
    opening: float
    ending: float
    checked_at: str | None
    offset_ms: int | None
    uncertainty_ms: int | None
    reference: str | None
    valid: bool

    def evidence(self):
        return dict(start=self.start.isoformat(), end=self.end.isoformat(), valid=self.valid,
                    sync_checked_at=self.checked_at, clock_offset_ms=self.offset_ms,
                    sync_uncertainty_ms=self.uncertainty_ms, reference=self.reference)


def clock_windows(plan, site, spec):
    """Choose one check for the entire window, never change the offset mid-journey."""
    before, after = capture_margins(spec)
    checks = [c for c in plan.clock_checks if c.camera_id == site.camera_id]
    baseline = datetime.fromisoformat(spec.sync_checked_at) if spec.sync_checked_at else None
    if checks and baseline and datetime.fromisoformat(checks[0].sync_checked_at) <= baseline:
        raise ValueError("Clock history must follow the original camera measurement.")
    previous_end = None
    for start, end in plan.windows(site):
        first = start - timedelta(seconds=before)
        last = end + timedelta(seconds=after)
        # Historical pilot fixtures measure the clock at the nominal opening.
        valid_from, valid_to = (start, end) if plan.pilot_start else (first, last)
        check = spec
        for candidate in checks:
            if datetime.fromisoformat(candidate.sync_checked_at) > valid_from:
                break
            check = candidate
        stamp = datetime.fromisoformat(check.sync_checked_at) if check.sync_checked_at else None
        valid = bool(spec.calibration_id and stamp and stamp <= valid_from
                     and valid_to - stamp <= timedelta(hours=plan.sync_valid_hours)
                     and check.clock_offset_ms is not None and check.sync_uncertainty_ms is not None
                     and check.sync_uncertainty_ms <= plan.sync_limit_ms)
        correction = (check.clock_offset_ms or 0) / 1000
        opening, ending = first.timestamp() - correction, last.timestamp() - correction
        if previous_end is not None and previous_end > opening:
            raise ValueError("Clock corrections would overlap scheduled camera recordings.")
        previous_end = ending
        yield ClockWindow(start, end, opening, ending, check.sync_checked_at, check.clock_offset_ms,
                          check.sync_uncertainty_ms, getattr(check, "reference", None), valid)


class TmcPoint(Strict):
    """An explicit link to the TTM survey register and the retained surveyor's evidence."""

    reference: str = Field(pattern=r"^TMC-[1-8]$")
    crs: str = Field(min_length=2, max_length=80)
    confirmation: str = Field(min_length=2, max_length=120)
    gate_arms: dict[str, str] = Field(default_factory=dict, max_length=12)

    @field_validator("gate_arms")
    @classmethod
    def verify_arms(cls, values):
        mapping = {identifier(k): identifier(v) for k, v in values.items()}
        if len(mapping) != len(values):
            raise ValueError("Each gate can be assigned to only one arm.")
        return mapping

    @field_validator("crs", "confirmation")
    @classmethod
    def evidence(cls, value):
        if value.strip().upper() in {"N/A", "TBD", "UNKNOWN", "PENDING", "NONE"} or "://" in value or "@" in value:
            raise ValueError("Provide a verified CRS and a local survey drawing reference.")
        return identifier(value)


class Site(Strict):
    id: ID
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["ATC", "TMC", "OD"]
    camera_id: CameraID | None = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    field_notes: str | None = Field(default=None, min_length=1, max_length=120)
    tmc_point: TmcPoint | None = Field(default=None, exclude_if=lambda v: v is None)
    directions: list[ID] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def check(self):
        identifier(self.name)
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("Provide both site coordinates in decimal degrees")
        if self.field_notes is not None:
            identifier(self.field_notes)
        if self.tmc_point:
            from .tmc_itc import SITES

            refs = {s["reference"] for k, s in SITES.items() if k[:3] == self.id[:3]}
            if self.kind=="ATC" or self.id not in SITES or self.tmc_point.reference not in refs:
                raise ValueError("The TTM reference must belong to the same numbered HSR figure.")
        if self.kind == "ATC":
            if self.camera_id or not self.directions or len(set(self.directions)) != len(self.directions):
                raise ValueError("A tube link needs unique directions and no camera")
        elif not self.camera_id or self.directions:
            raise ValueError("Assign one continuous camera view per video site")
        return self


class Mapping(Strict):
    video_classes: dict[str, str] = Field(default_factory=lambda: {key: key for key in CLASSES})
    tube_classes: dict[str, str] = Field(default_factory=dict, max_length=128)
    approval_reference: str | None = None

    @model_validator(mode="after")
    def check(self):
        # Keep existing approved mappings intact when reopening an older project.
        keys = set(self.video_classes)
        schemes = (set(CLASSES), set(CLASSES) - {"3W"}, set(ITC_CLASSES))
        if keys not in schemes or self.video_classes["UNKNOWN"] != "UNKNOWN":
            raise ValueError("Provide all video classes and preserve UNKNOWN")
        for mapping in (self.video_classes, self.tube_classes):
            for k, v in mapping.items():
                if k != identifier(k) or v != identifier(v) or (k.upper() == "UNKNOWN" and v != "UNKNOWN"):
                    raise ValueError("Check class names")
        if self.approval_reference is not None:
            identifier(self.approval_reference)
        return self


def effective_class(event, mapping):
    """Return the source decision, before grouping. Never expand a coarse label."""
    if event.get("manual"):
        return event["manual"] if event["manual"] in mapping else "UNKNOWN"
    if event.get("conflict"):
        return "UNKNOWN"
    if "CAR" in mapping:
        if event.get("auto") == "3W":
            return "UNKNOWN"
        return event.get("itc_auto") or "UNKNOWN"
    label = event.get("auto")
    return label if label in mapping else "UNKNOWN"


class QuarterReference(Strict):
    location_id: ID
    start_local: datetime

    @field_validator("start_local")
    @classmethod
    def aligned(cls, value):
        if value.utcoffset() != timedelta(hours=4) or quarter(value) != value:
            raise ValueError("Use an exact Dubai quarter hour with +04:00 offset")
        return value


class Outage(QuarterReference):
    direction: ID
    reason: str

    _text = field_validator("reason")(identifier)


class CountCheck(QuarterReference):
    movement: str
    reviewer: str
    reference: str
    counts: dict[str, Annotated[int, Field(ge=0, le=999999999)]] = Field(min_length=1, max_length=128)

    _text = field_validator("movement", "reviewer", "reference")(identifier)


class FieldLog(Strict):
    location_id: ID
    day: date
    weather: str
    incidents: str
    roadworks: str
    supervisor: str
    reference: str

    _text = field_validator("weather", "incidents", "roadworks", "supervisor", "reference")(identifier)


class SurveyEvidence(Strict):
    """Operator declarations. External approval is never inferred from these entries."""
    firm_reference: str | None = None
    police_noc: str | None = None
    method_reference: str | None = None
    dates_reference: str | None = None
    layout_reference: str | None = None
    od_reference: str | None = None
    variation_reference: str | None = None
    notice_reference: str | None = None
    notified_at: datetime | None = None
    counter_validation: str | None = None
    video_validation: str | None = None
    tolerances_reference: str | None = None
    max_class_difference: int | None = Field(default=None, ge=0)
    max_total_difference: int | None = Field(default=None, ge=0)
    field_logs: list[FieldLog] = Field(default_factory=list, max_length=500)
    outages: list[Outage] = Field(default_factory=list, max_length=50000)
    count_checks: list[CountCheck] = Field(default_factory=list, max_length=20000)

    @field_validator("*")
    @classmethod
    def safe_reference(cls, value):
        if isinstance(value, str):
            if "://" in value or "@" in value:
                raise ValueError("Use an evidence ID, never a URL or credentials")
            return identifier(value)
        if isinstance(value, datetime) and value.utcoffset() is None:
            raise ValueError("Include a UTC offset for the notification time")
        return value

    def excluded(self):
        return {(o.location_id, o.start_local.isoformat(), o.direction): o.reason for o in self.outages}

    def validate_schedule(self, plan):
        sites = {s.id: s for s in plan.sites}
        if len(self.excluded()) != len(self.outages):
            raise ValueError("Duplicate counter outage")
        seen = set()
        for row in self.field_logs:
            site = sites.get(row.location_id)
            if not site or not any(a.date() <= row.day <= (b - timedelta(microseconds=1)).date()
                                   for a, b in plan.windows(site)):
                raise ValueError("Field log is outside the site schedule")
            key = (site.id, row.day)
            if key in seen:
                raise ValueError("Duplicate daily site log")
            seen.add(key)
        seen = set()
        for row in [*self.outages, *self.count_checks]:
            site = sites.get(row.location_id)
            if not site or not any(a <= row.start_local < b for a, b in plan.windows(site)):
                raise ValueError("Evidence outside scheduled site quarters")
            if isinstance(row, Outage):
                if row.direction not in site.directions:
                    raise ValueError("Outage requires a scheduled ATC direction")
                continue
            if site.kind == "ATC" and row.movement not in site.directions:
                raise ValueError("Independent counts require a valid direction")
            mapping = plan.mapping.tube_classes if site.kind == "ATC" else plan.mapping.video_classes
            if set(row.counts) != set(mapping.values()) - {"UNKNOWN"}:
                raise ValueError("Include every reported class with explicit zeros, excluding UNKNOWN")
            key = (site.id, row.start_local, row.movement)
            if key in seen:
                raise ValueError("Duplicate independent count")
            seen.add(key)


class Project(Strict):
    project_id: ID
    name: str = Field(min_length=1, max_length=100)
    sites: list[Site] = Field(min_length=1, max_length=30)
    atc_start: date
    tmc_tuesday: date
    holidays: list[date] = Field(default_factory=list)
    calendar_confirmed: bool = False
    adr_weekend: list[date] = Field(default_factory=list, max_length=2)
    weekend_reference: str | None = None
    sync_limit_ms: int = Field(default=100, ge=0, le=10000)
    sync_valid_hours: int = Field(default=72, ge=1, le=168)
    clock_checks: list[ClockCheck] = Field(default_factory=list, max_length=256)
    mapping: Mapping = Field(default_factory=Mapping)
    itc: SurveyEvidence = Field(default_factory=SurveyEvidence)
    od_review: list[ODReview] = Field(default_factory=list, max_length=10000)
    tube_columns: dict[str, str] = Field(default_factory=dict)
    # A pilot is always a rehearsal, regardless of approval metadata.
    pilot_start: datetime | None = None
    pilot_quarters: int = Field(default=1, ge=1, le=12)

    @model_validator(mode="after")
    def check(self):
        identifier(self.name)
        if self.tmc_tuesday.weekday() != 1 or self.tmc_tuesday.year > 9998 or self.atc_start.year > 9998:
            raise ValueError("Select a valid Tuesday")
        if self.adr_weekend and (
            not self.weekend_reference
            or not self.weekend_reference.strip()
            or len(set(self.adr_weekend)) != len(self.adr_weekend)
            or any(d.weekday() < 5 for d in self.adr_weekend)
        ):
            raise ValueError("Weekend work needs agreed weekend dates and a reference")
        ids = [s.id.casefold() for s in self.sites]
        cameras = [s.camera_id for s in self.sites if s.camera_id]
        if len(ids) != len(set(ids)) or len(cameras) != len(set(cameras)):
            raise ValueError("Duplicate survey locations or camera assignments")
        points = [s.tmc_point.reference for s in self.sites if s.tmc_point]
        if len(points) != len(set(points)):
            raise ValueError("Each TTM video reference belongs to only one junction.")
        latest = {}
        for check in self.clock_checks:
            stamp = datetime.fromisoformat(check.sync_checked_at)
            cid = check.camera_id
            if cid not in cameras or (cid in latest and stamp <= latest[cid]):
                raise ValueError("Use assigned cameras and strictly increasing clock measurements.")
            if check.sync_uncertainty_ms > self.sync_limit_ms:
                raise ValueError("Clock uncertainty exceeds the project limit.")
            latest[cid] = stamp
        if self.od_review:
            valid = {(s.id, q.isoformat()) for s in self.sites if s.kind == "OD" for q in self.quarters(s)}
            if any(key[:2] not in valid for key in review_index(self.od_review)):
                raise ValueError("OD review requires a scheduled weaving site and quarter")
        if self.pilot_start:
            t = self.pilot_start
            if t.utcoffset() != timedelta(hours=4) or quarter(t) != t:
                raise ValueError("Pilot must start at a Dubai quarter hour")
        self.itc.validate_schedule(self)
        return self

    def windows(self, site):
        if site.kind == "ATC":
            first = datetime.combine(self.atc_start, time(), DUBAI)
            yield first, first + timedelta(days=7)
        elif self.pilot_start:
            yield self.pilot_start, self.pilot_start + self.pilot_quarters * QUARTER
        else:
            days = [self.tmc_tuesday, self.tmc_tuesday + timedelta(days=1)]
            if site.id in ("F01-TMC-1", "F01-TMC-2"):
                days += self.adr_weekend
            for day in sorted(days):
                for hour in (6, 12, 17):
                    start = datetime.combine(day, time(hour), DUBAI)
                    yield start, start + timedelta(hours=3)

    def quarters(self, site):
        for start, end in self.windows(site):
            while start < end:
                yield start
                start += QUARTER

    @property
    def standard_schedule(self):
        return (self.atc_start <= self.tmc_tuesday <= self.atc_start + timedelta(days=5)
                and all(len(s.directions) >= 2 for s in self.sites if s.kind == "ATC"))

    @property
    def full_scope(self):
        matches = {s.id: s.kind for s in self.sites} == {s["id"]: s["kind"] for s in register()}
        return not self.pilot_start and matches and (self.standard_schedule or bool(self.itc.variation_reference))

    def storage(self, home):
        return home / "surveys" / self.project_id / "tubes"

    def token(self, config):
        return sha256((self.model_dump_json() + config.fingerprint).encode()).hexdigest()

    def problems(self, config, *, include_clock=True):
        errors = []
        cameras = {s.camera_id: s for s in config.cameras} if config else {}
        if not self.calendar_confirmed:
            errors.append("Confirm school term, representative dates and holiday exclusions.")
        if not any(s.camera_id for s in self.sites):
            errors.append("No video sites assigned.")
        for site in self.sites:
            if any(
                start.date() <= d <= (end - timedelta(microseconds=1)).date()
                for start, end in self.windows(site)
                for d in self.holidays
            ):
                errors.append(f"{site.id} overlaps a holiday.")
            if site.camera_id:
                spec = cameras.get(site.camera_id)
                if (
                    not spec
                    or not spec.movement
                    or spec.site != site.id
                    or spec.movement["kind"] != ("turning" if site.kind == "TMC" else "weaving")
                ):
                    errors.append(f"{site.id} needs matching camera, site and gate geometry.")
                    continue
                windows = list(clock_windows(self, site, spec))
                if not spec.calibration_id:
                    errors.append(f"{site.id} needs calibration and a measured clock correction.")
                elif include_clock and not all(w.valid for w in windows):
                    errors.append(f"{site.id} clock check does not cover all windows.")
                if any(
                    (b - a).total_seconds() + sum(capture_margins(spec)) > config.shift_hours * 3600
                    for a, b in self.windows(site)
                ):
                    errors.append(f"{site.id} needs a longer shift limit including capture margins.")
        return errors


def quarter(t):
    return t.replace(minute=t.minute // 15 * 15, second=0, microsecond=0)


def load_plan(home):
    path = home / "hsr.json"
    if path.resolve() != path or path.stat().st_size > MAX_PLAN_BYTES:
        raise ValueError("Invalid project file")
    project = Project.model_validate_json(path.read_bytes().decode("utf-8-sig"))
    return project, load_config(home) if (home / "cameras.json").exists() else None


def template(monday):
    if monday.weekday() != 0:
        raise ValueError("Use a Monday for the starter week")
    sites = []
    cameras = []
    for row in register():
        if row["kind"] == "ATC":
            sites.append(Site(**row, directions=["forward", "reverse"]))
        else:
            cid = f"cam{len(cameras) + 1:02}"
            sites.append(Site(**row, camera_id=cid))
            cameras.append(
                dict(
                    camera_id=cid,
                    site=row["id"],
                    name=row["name"],
                    main=f"rtsp://127.0.0.1:19555/{cid}",
                    movement=example_geometry(row["kind"]),
                    line=[0.03, 0.5, 0.97, 0.5],
                )
            )
    return Project(
        project_id=f"HSR-{monday}",
        name="HSR traffic survey",
        mapping=Mapping(video_classes={k: k for k in ITC_CLASSES}, tube_classes={k: k for k in ATC_CLASSES}),
        sites=sites,
        atc_start=monday,
        tmc_tuesday=monday + timedelta(days=1),
    ), FieldConfig(cameras=cameras)
