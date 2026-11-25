from dataclasses import dataclass, field
from datetime import datetime, date
from typing import Annotated,Literal
from uuid import UUID

from pydantic import Field, StrictInt, StrictStr, model_validator
from app.domain.contracts import StrictModel, Timestamp, DayDate

OPERATIONS = ('model','search_web_guides','extract_web_content','search_places','get_place_details','get_route')
GROUP = dict(model='model',search_web_guides='search',extract_web_content='extract',search_places='place',get_place_details='place',get_route='route')


class ExecutionRejected(RuntimeError):
    def __init__(self, code):
        self.code=code
        super().__init__(code)


class ToolError(StrictModel):
    code: Literal['TIMEOUT','RATE_LIMITED','UNAUTHORIZED','UNAVAILABLE','INVALID_RESPONSE','BUDGET_EXHAUSTED']
    message: str = Field(min_length=1,max_length=300)
    retryable: bool


class ToolResult(StrictModel):
    status: Literal['hit','miss','error']
    data: dict | None
    source: str = Field(min_length=1,max_length=100)
    observed_at: Timestamp
    expires_at: Timestamp | None
    evidence_id: UUID | None
    error: ToolError | None

    @model_validator(mode='after')
    def shape(self):
        if self.status=='error' and (self.error is None or self.data is not None): raise ValueError('Invalid error result')
        if self.status!='error' and self.error is not None: raise ValueError('Unexpected error')
        if self.status=='hit' and (self.data is None or self.evidence_id is None): raise ValueError('Hit requires evidence')
        return self


class Observation(StrictModel):
    status: Literal['hit','miss','error']
    data: dict | None
    source: str
    observed_at: Timestamp
    expires_at: Timestamp | None
    data_origin: Literal['REAL','FIXTURE']
    error: ToolError | None = None
    retry_after: float | None = None
    input_tokens: StrictInt | None = Field(default=None,ge=0)
    output_tokens: StrictInt | None = Field(default=None,ge=0)
    billing: dict = Field(default_factory=dict)
    model: str | None = None


class ModelResult(StrictModel):
    status: Literal['hit','error']
    candidate: dict | None
    model: str | None
    input_tokens: StrictInt | None
    output_tokens: StrictInt | None
    error: ToolError | None
    invocation_id: UUID
    dispatch_kind: Literal['OUTBOUND','COALESCED'] = 'OUTBOUND'
    provenance: Literal['MODEL_UNVERIFIED'] = 'MODEL_UNVERIFIED'


class EvidenceView(StrictModel):
    evidence_id: UUID
    kind: Literal['WEB','PLACE','ROUTE','OPENING','WEATHER','FIXTURE']
    source: str = Field(min_length=1,max_length=100)
    source_url: str | None
    observed_at: Timestamp
    expires_at: Timestamp | None
    data_origin: Literal['REAL','FIXTURE']
    content_excerpt: str = Field(max_length=10000)
    subject_refs: list[Annotated[str,Field(min_length=1,max_length=128)]] = Field(max_length=50)
    missing_fields: list[Annotated[str,Field(min_length=1,max_length=100)]] = Field(max_length=30)


class SearchWeb(StrictModel):
    query: StrictStr = Field(min_length=1,max_length=500)
    max_results: StrictInt = Field(default=3,ge=1,le=5)


class ExtractWeb(StrictModel):
    urls: list[StrictStr] = Field(min_length=1,max_length=5)


class SearchPlaces(StrictModel):
    query: StrictStr = Field(min_length=1,max_length=100)
    city: Literal['杭州'] = '杭州'


class Details(StrictModel):
    place_id: StrictStr = Field(min_length=1,max_length=64,pattern=r'^[A-Za-z0-9]+$')


class RouteQuery(StrictModel):
    from_place_id: StrictStr = Field(min_length=1,max_length=64,pattern=r'^[A-Za-z0-9]+$')
    to_place_id: StrictStr = Field(min_length=1,max_length=64,pattern=r'^[A-Za-z0-9]+$')
    mode: Literal['walk','public_transit','taxi']
    date: DayDate
    time: StrictStr = Field(default='10:00',pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')


@dataclass(frozen=True)
class Policy:
    model: int = 10
    search: int = 3
    extract: int = 3
    place: int = 20
    route: int = 20
    input_tokens: int = 80000
    output_tokens: int = 20000
    max_output_tokens: int = 4096
    deadline_seconds: float = 480
    model_timeout: float = 60
    tool_timeout: float = 15
    attempts: int = 2
    concurrency: int = 4
    wait_timeout: float = 15

    def __post_init__(self):
        ceilings=dict(model=10,search=3,extract=3,place=20,route=20,input_tokens=80000,output_tokens=20000,max_output_tokens=4096,attempts=2,concurrency=4)
        if any(type(getattr(self,k)) is not int or not 1<=getattr(self,k)<=v for k,v in ceilings.items()): raise ValueError('Invalid server policy')
        if not all(0<x<=480 for x in [self.deadline_seconds,self.model_timeout,self.tool_timeout,self.wait_timeout]): raise ValueError('Invalid server timeout')


@dataclass(frozen=True)
class ExecutionContext:
    principal: object = field(repr=False)
    run_id: UUID
    deadline: datetime
    allowed: tuple
    signature: str = field(repr=False)
