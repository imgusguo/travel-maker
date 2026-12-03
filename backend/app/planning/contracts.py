from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, Field, StrictInt, field_validator

from app.domain.contracts import (
    Budget, Category, Constraints, DayDate, Itinerary, LocationHint, Mode, Nonnegative, Party,
    Pace, StrictModel, Text100, Text200, Timestamp, TravelModes, WalkMinutes, VerificationReport, parse_rfc3339, unique,
)
from app.health import ApiError


Days = Annotated[StrictInt, Field(ge=1, le=3)]
Status = Literal['QUEUED', 'RUNNING', 'CANCEL_REQUESTED', 'CANCELLED', 'FAILED', 'SUCCEEDED']
Stage = Literal['ACCEPTED', 'NORMALIZING', 'READING_PREFERENCES', 'RESEARCHING', 'GROUNDING',
                'BUILDING_CONTEXT', 'PLANNING', 'CHECKING', 'REPAIRING', 'SAVING', 'FINISHED']


class RequirementsInput(StrictModel):
    city: Literal['杭州']
    timezone: Literal['Asia/Shanghai']
    start_date: DayDate = None
    days: Days = None
    arrival_at: Timestamp = None
    departure_at: Timestamp = None
    party: Party = None
    budget: Budget = None
    lodging: LocationHint | None = None
    travel_modes: TravelModes = None
    constraints: Constraints = None

    @field_validator('arrival_at', 'departure_at', mode='before')
    @classmethod
    def raw_timestamp(cls, value):
        return parse_rfc3339(value)


class GenerateRequest(StrictModel):
    kind: Literal['GENERATE']
    client_message_id: UUID
    text: Annotated[str, Field(strict=True, min_length=1, max_length=4000)]
    requirements: RequirementsInput


class ModifyRequest(StrictModel):
    kind: Literal['MODIFY']
    client_message_id: UUID
    text: Annotated[str, Field(strict=True, min_length=1, max_length=4000)]
    trip_id: UUID
    expected_revision: Annotated[StrictInt, Field(ge=1, le=2147483647)]
    target_days: Annotated[list[Days], Field(min_length=1, max_length=3), AfterValidator(unique)]


RunRequest = Annotated[GenerateRequest | ModifyRequest, Field(discriminator='kind')]


class ConfirmRequest(StrictModel):
    expected_revision: Annotated[StrictInt, Field(ge=1, le=2147483647)]
    content_hash: Annotated[str, Field(strict=True, pattern='^[0-9a-f]{64}$')]


class Confirmed(StrictModel):
    trip_id: UUID
    revision: int
    proposal_id: UUID


class ProposalView(StrictModel):
    proposal_id: UUID
    trip_id: UUID
    base_revision: int
    source_run_id: UUID
    status: Literal['READY', 'CONFIRMED', 'EXPIRED', 'REJECTED']
    content_hash: str
    impact_days: list[int]
    itinerary: Itinerary
    verification_report: VerificationReport
    expires_at: Timestamp
    confirmed_revision: int | None
    diff_json: dict


class Accepted(StrictModel):
    run_id: UUID
    thread_id: UUID
    status: Literal['QUEUED']
    message_id: UUID
    status_url: str


class CancelView(StrictModel):
    run_id: UUID
    status: Literal['CANCEL_REQUESTED', 'CANCELLED']


class Result(StrictModel):
    kind: Literal['TRIP_DRAFT', 'PROPOSAL']
    trip_id: UUID
    revision: int | None
    proposal_id: UUID | None


class UsageView(StrictModel):
    model_calls: int
    tool_calls: int
    input_tokens: int | None
    output_tokens: int | None
    estimated_cost_minor: int | None
    currency: Literal['CNY'] = 'CNY'
    accounting_status: Literal['KNOWN', 'PARTIAL', 'UNKNOWN']


class RunView(StrictModel):
    run_id: UUID
    thread_id: UUID
    kind: Literal['GENERATE', 'MODIFY']
    status: Status
    stage: Stage
    requirements_version: int
    result: Result | None
    error: ApiError | None
    usage: UsageView
    created_at: Timestamp
    updated_at: Timestamp


class ExtractedConstraints(StrictModel):
    pace: Pace | None
    max_walk_minutes_per_day: WalkMinutes | None
    dietary_restrictions: list[Text100] | None
    must_visit: list[Text100] | None
    accessibility_notes: list[Text200] | None
    prefer_indoor: bool | None


class NormalizedInput(StrictModel):
    start_date: DayDate | None
    days: Days | None
    arrival_at: Timestamp | None
    departure_at: Timestamp | None
    party: Party | None
    budget: Budget | None
    lodging: LocationHint | None
    travel_modes: list[Mode] | None
    constraints: ExtractedConstraints
    questions: Annotated[list[Text200], Field(max_length=5)]


class OutlineDay(StrictModel):
    day_index: Days
    labels: Annotated[list[Text200], Field(min_length=1, max_length=6)]
    mode: Mode


class Outline(StrictModel):
    title: Text200
    days: Annotated[list[OutlineDay], Field(min_length=1, max_length=3)]


class Estimate(StrictModel):
    category: Category
    amount_minor: Nonnegative | None


class StopDraft(StrictModel):
    label: Text200
    kind: Literal['VISIT', 'MEAL', 'REST']
    environment: Literal['INDOOR', 'OUTDOOR', 'MIXED', 'UNKNOWN']
    start_at: Timestamp
    end_at: Timestamp
    costs: Annotated[list[Estimate], Field(max_length=4)]


class Connection(StrictModel):
    mode: Mode
    estimate_minor: Nonnegative | None


class DayDraft(StrictModel):
    stops: Annotated[list[StopDraft], Field(min_length=1, max_length=6)]
    connections: Annotated[list[Connection], Field(max_length=5)]


class CostEdit(Estimate):
    cost_index: Annotated[StrictInt, Field(ge=0, le=9)] | None = None


class StopReplacement(StopDraft):
    stop_id: UUID
    costs: Annotated[list[CostEdit], Field(max_length=4)]


class DayEdits(StrictModel):
    replacements: Annotated[list[StopReplacement], Field(max_length=12)]
    questions: Annotated[list[Text200], Field(max_length=5)]
