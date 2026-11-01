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


from app.domain.contracts import (
    PlaceRef, LocationHint, Party, Budget, Constraints, TripRequirements, Cost,
    TripStop, RouteLeg, TripDay, CostSummary, Itinerary, Issue, Quality, VerificationReport,
)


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
