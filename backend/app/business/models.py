"""Explicit p0.v1 public projections, independent of ORM/storage envelopes.

Nested trip objects cover only the saved history returned in P0-04. They do
not calculate travel rules, normalize requirements or certify stored facts.
"""
import re
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BeforeValidator, Field, StrictBool, StrictInt, StrictStr, model_validator

from app.health import StrictModel


def unique(values):
    if len(values) != len(set(values)):
        raise ValueError('Duplicate elements are not allowed')
    return values


def decimal_integer(value):
    if type(value) is int:
        return value
    if type(value) is str and re.fullmatch(r'0|[1-9][0-9]*', value):
        return int(value)
    raise ValueError('Expected a decimal integer')


def explicit_time(value):
    if not isinstance(value, (str, datetime)):
        raise ValueError('Expected an aware RFC3339 timestamp')
    return value


def explicit_date(value):
    if type(value) is date or (type(value) is str and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value)):
        return value
    raise ValueError('Expected an ISO date')


Timestamp = Annotated[AwareDatetime, BeforeValidator(explicit_time)]
DayDate = Annotated[date, BeforeValidator(explicit_date)]
Nonnegative = Annotated[StrictInt, Field(ge=0)]
Positive = Annotated[StrictInt, Field(ge=1)]
QueryInteger = Annotated[int, BeforeValidator(decimal_integer)]
Text100 = Annotated[StrictStr, Field(min_length=1, max_length=100)]
Text200 = Annotated[StrictStr, Field(min_length=1, max_length=200)]
Pace = Literal['RELAXED', 'BALANCED', 'COMPACT']
MemoryKey = Literal['pace', 'max_walk_minutes_per_day', 'dietary_restrictions', 'prefer_indoor']
Diet = Annotated[list[Text100], Field(max_length=20, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]
WalkMinutes = Annotated[StrictInt, Field(ge=0, le=720)]
PreferenceValue = StrictBool | WalkMinutes | Pace | Diet
DataOrigin = Literal['REAL', 'FIXTURE']
Ids20 = Annotated[list[UUID], Field(max_length=20, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]
Ids10 = Annotated[list[UUID], Field(max_length=10, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]
Mode = Literal['walk', 'public_transit', 'taxi']
Category = Literal['local_transport', 'attractions', 'meals', 'lodging']


def check_preference(key, value):
    valid = {
        'pace': type(value) is str and value in ('RELAXED', 'BALANCED', 'COMPACT'),
        'max_walk_minutes_per_day': type(value) is int and 0 <= value <= 720,
        'dietary_restrictions': type(value) is list,
        'prefer_indoor': type(value) is bool,
    }
    if not valid.get(key, False):
        raise ValueError('Preference value does not match the path key')


class PreferenceWrite(StrictModel):
    expected_version: Nonnegative
    value: PreferenceValue
    scope: Literal['GLOBAL']


class Preference(StrictModel):
    key: MemoryKey
    value: PreferenceValue
    version: Positive
    scope: Literal['GLOBAL']
    confirmed: Literal[True]
    source: Literal['MANUAL', 'EXPLICIT_CONVERSATION']
    updated_at: Timestamp

    @model_validator(mode='after')
    def key_value(self):
        check_preference(self.key, self.value)
        return self


class PreferenceVersion(StrictModel):
    key: MemoryKey
    version: Positive
    deleted: StrictBool


class Memories(StrictModel):
    items: list[Preference]
    versions: list[PreferenceVersion]


class PageQuery(StrictModel):
    cursor: Annotated[str, Field(min_length=1, max_length=2048)] | None = None
    limit: Annotated[QueryInteger, Field(ge=1, le=100)] = 20


class MessageQuery(StrictModel):
    after_sequence: Annotated[QueryInteger, Field(ge=0)] = 0
    limit: Annotated[QueryInteger, Field(ge=1, le=100)] = 20


class DeleteQuery(StrictModel):
    expected_version: Annotated[QueryInteger, Field(ge=0)]


class CreateThreadRequest(StrictModel):
    title: Text100


class ThreadCreated(StrictModel):
    thread_id: UUID
    title: Text100
    created_at: Timestamp


class ThreadView(ThreadCreated):
    updated_at: Timestamp


class ThreadPage(StrictModel):
    items: list[ThreadView]
    next_cursor: str | None


class MessageReference(StrictModel):
    kind: Literal['TRIP_REVISION', 'PROPOSAL', 'EVIDENCE']
    id: UUID
    revision: Positive | None

class MessageView(StrictModel):
    message_id: UUID
    thread_id: UUID
    sequence: Positive
    role: Literal['user', 'assistant']
    content: Annotated[StrictStr, Field(max_length=20000)]
    status: Literal['PENDING', 'COMPLETED', 'FAILED', 'CANCELLED']
    run_id: UUID | None
    references: Annotated[list[MessageReference], Field(max_length=100)]
    created_at: Timestamp
    updated_at: Timestamp


class MessagePage(StrictModel):
    items: list[MessageView]
    next_cursor: Positive | None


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
    travel_modes: Annotated[list[Mode], Field(min_length=1, max_length=3, json_schema_extra={"uniqueItems": True}), AfterValidator(unique)]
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


class TripRevisionView(StrictModel):
    trip_id: UUID
    revision: Positive
    source_run_id: UUID
    submission_key: Text100
    itinerary: Itinerary
    verification_report: VerificationReport
    created_at: Timestamp


class TripView(StrictModel):
    trip_id: UUID
    title: Text200
    current_revision: Positive
    updated_at: Timestamp
    quality: Quality
    data_origin: DataOrigin


class TripPage(StrictModel):
    items: list[TripView]
    next_cursor: str | None


class RevisionView(StrictModel):
    revision: Positive
    source_run_id: UUID
    created_at: Timestamp
    quality: Quality
    data_origin: DataOrigin


class RevisionPage(StrictModel):
    items: list[RevisionView]
    next_cursor: str | None
