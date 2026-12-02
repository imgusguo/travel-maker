"""Shared accepted p0.v1 travel contracts, independent of API and storage.

Re-exported by business.models for public-history compatibility. Cross-field
domain rules live in validation/verify rather than changing API shape checks.
"""
import re
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BeforeValidator, Field, StrictInt, StrictStr, model_validator

from pydantic import BaseModel, ConfigDict


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def unique(values):
    if len(values) != len(set(values)):
        raise ValueError('Duplicate elements are not allowed')
    return values


def explicit_time(value):
    if not isinstance(value, (str, datetime)):
        raise ValueError('Expected an aware RFC3339 timestamp')
    return value


def parse_rfc3339(value):
    if not isinstance(value, str) or not re.fullmatch(
        r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?'
        r'(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)', value, re.ASCII | re.IGNORECASE,
    ):
        raise ValueError('Expected an RFC3339 timestamp with an explicit timezone')
    return datetime.fromisoformat(value.upper())


def explicit_date(value):
    if type(value) is date or (type(value) is str and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value)):
        return value
    raise ValueError('Expected an ISO date')


Timestamp = Annotated[AwareDatetime, BeforeValidator(explicit_time)]
DayDate = Annotated[date, BeforeValidator(explicit_date)]
Nonnegative = Annotated[StrictInt, Field(ge=0)]
Positive = Annotated[StrictInt, Field(ge=1)]
Text100 = Annotated[StrictStr, Field(min_length=1, max_length=100)]
Text200 = Annotated[StrictStr, Field(min_length=1, max_length=200)]
Pace = Literal['RELAXED', 'BALANCED', 'COMPACT']
Diet = Annotated[list[Text100], Field(max_length=20, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]
WalkMinutes = Annotated[StrictInt, Field(ge=0, le=720)]
DataOrigin = Literal['REAL', 'FIXTURE']
Ids20 = Annotated[list[UUID], Field(max_length=20, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]
Ids10 = Annotated[list[UUID], Field(max_length=10, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]
Mode = Literal['walk', 'public_transit', 'taxi']
TravelModes = Annotated[list[Mode], Field(min_length=1, max_length=3, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]
Category = Literal['local_transport', 'attractions', 'meals', 'lodging']


class PlaceRef(StrictModel):
    provider: Literal['amap', 'fixture']
    place_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]


class LocationHint(StrictModel):
    label: Text200
    place_ref: PlaceRef | None


class Party(StrictModel):
    adults: Annotated[StrictInt, Field(ge=1, le=8)]
    children: Annotated[StrictInt, Field(ge=0, le=8)]
    seniors: Annotated[StrictInt, Field(ge=0, le=8)]


class Budget(StrictModel):
    amount_minor: Annotated[StrictInt, Field(ge=1, le=100000000)]
    currency: Literal['CNY']
    basis: Literal['PER_PERSON']
    included_categories: Annotated[list[Category], Field(min_length=1, max_length=4, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]


class Constraints(StrictModel):
    pace: Pace
    max_walk_minutes_per_day: WalkMinutes | None
    dietary_restrictions: Diet
    must_visit: Annotated[list[Text100], Field(max_length=8, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]
    accessibility_notes: Annotated[list[Text200], Field(max_length=10)]


class TripRequirements(StrictModel):
    city: Literal['杭州']
    timezone: Literal['Asia/Shanghai']
    start_date: DayDate
    days: Annotated[StrictInt, Field(ge=1, le=3)]
    arrival_at: Timestamp
    departure_at: Timestamp
    party: Party
    budget: Budget
    lodging: LocationHint | None
    travel_modes: TravelModes
    constraints: Constraints


class Cost(StrictModel):
    category: Category
    amount_minor: Nonnegative | None
    currency: Literal['CNY']
    basis: Literal['PER_PERSON']
    status: Literal['KNOWN', 'ESTIMATED', 'UNKNOWN']
    evidence_ids: Ids10

    @model_validator(mode='after')
    def unknown_is_null(self):
        if (self.status == 'UNKNOWN') != (self.amount_minor is None):
            raise ValueError('Unknown amount must be null')
        return self


class TripStop(StrictModel):
    stop_id: UUID
    kind: Literal['VISIT', 'MEAL', 'REST']
    label: Text200
    place_ref: PlaceRef | None
    environment: Literal['INDOOR', 'OUTDOOR', 'MIXED', 'UNKNOWN']
    start_at: Timestamp
    end_at: Timestamp
    costs: Annotated[list[Cost], Field(max_length=10)]
    evidence_ids: Ids20
    recommendation_evidence_ids: Ids20


class RouteLeg(StrictModel):
    leg_id: UUID
    from_stop_id: UUID
    to_stop_id: UUID
    mode: Mode
    duration_minutes: Annotated[StrictInt, Field(ge=0, le=1440)] | None
    distance_meters: Nonnegative | None
    status: Literal['VERIFIED', 'UNKNOWN', 'CONFLICT', 'NOT_CHECKED']
    costs: Annotated[list[Cost], Field(max_length=5)]
    evidence_ids: Ids10


class TripDay(StrictModel):
    day_index: Annotated[StrictInt, Field(ge=1, le=3)]
    date: DayDate
    stops: Annotated[list[TripStop], Field(min_length=1, max_length=12)]
    route_legs: Annotated[list[RouteLeg], Field(max_length=11)]


class CostSummary(StrictModel):
    known_minor: Nonnegative
    estimated_minor: Nonnegative
    unknown_item_count: Nonnegative
    currency: Literal['CNY']
    basis: Literal['PER_PERSON']


class Itinerary(StrictModel):
    schema_version: Literal['p0.v1']
    title: Text200
    requirements: TripRequirements
    days: Annotated[list[TripDay], Field(min_length=1, max_length=3)]
    cost_summary: CostSummary
    data_origin: DataOrigin


class Issue(StrictModel):
    issue_id: UUID
    axis: Literal['STRUCTURE', 'FACT']
    severity: Literal['ERROR', 'WARNING', 'INFO']
    rule_code: Text100
    paths: Annotated[list[Annotated[StrictStr, Field(pattern=r'^/')]], Field(min_length=1, max_length=10)]
    message: Annotated[StrictStr, Field(min_length=1, max_length=500)]
    evidence_ids: Ids20


class Quality(StrictModel):
    structure_status: Literal['PASS', 'WARN', 'FAIL']
    fact_status: Literal['VERIFIED', 'PARTIAL', 'UNKNOWN', 'CONFLICT']


class VerificationReport(Quality):
    report_id: UUID
    engine_version: Literal['p0.v1']
    checked_at: Timestamp
    issues: Annotated[list[Issue], Field(max_length=200)]
    unverified_items: Annotated[list[Text200], Field(max_length=100)]
    cost_summary: CostSummary


