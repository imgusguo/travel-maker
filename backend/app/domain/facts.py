"""Small caller-normalized facts. This is not a provider adapter or trust service."""
from datetime import datetime, time, timedelta, timezone
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.contracts import (
    StrictModel, PlaceRef, Timestamp, DayDate, Nonnegative, Mode, Text200,
)


class Evidence(StrictModel):
    evidence_id: UUID
    source: Text200 | None = None
    places: list[PlaceRef] = Field(default_factory=list, max_length=2)
    date: DayDate | None = None
    collected_at: Timestamp | None = None
    expires_at: Timestamp | None = None
    status: Literal['HIT', 'MISS', 'ERROR', 'UNKNOWN'] = 'UNKNOWN'
    data_origin: Literal['REAL', 'FIXTURE'] = 'FIXTURE'


class Window(StrictModel):
    start_at: Timestamp
    end_at: Timestamp

    @model_validator(mode='after')
    def ordered(self):
        if self.end_at <= self.start_at:
            raise ValueError('Invalid opening interval')
        return self


class Opening(StrictModel):
    place_ref: PlaceRef | None = None
    date: DayDate | None = None
    status: Literal['OPEN', 'CLOSED', 'UNKNOWN', 'CONFLICT'] = 'UNKNOWN'
    windows: list[Window] = Field(default_factory=list, max_length=12)
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=10)


class Route(StrictModel):
    from_place: PlaceRef | None = None
    to_place: PlaceRef | None = None
    date: DayDate | None = None
    mode: Mode | None = None
    status: Literal['KNOWN', 'UNKNOWN', 'CONFLICT'] = 'UNKNOWN'
    duration_minutes: Nonnegative | None = None
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=10)


class MustVisit(StrictModel):
    label: Text200 | None = None
    place_ref: PlaceRef | None = None
    date: DayDate | None = None
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=10)


class Facts(StrictModel):
    evidence: list[Evidence] = Field(default_factory=list, max_length=200)
    openings: list[Opening] = Field(default_factory=list, max_length=100)
    routes: list[Route] = Field(default_factory=list, max_length=100)
    must_visit: list[MustVisit] = Field(default_factory=list, max_length=32)


def identity(place):
    return (place.provider, place.place_id) if place is not None else None


class FactIndex:
    def __init__(self, facts, checked_at, origin):
        self.facts, self.checked_at, self.origin = facts, checked_at, origin
        self.evidence = {row.evidence_id: row for row in facts.evidence}

    def supports(self, ids, places, day):
        if not ids:
            return False
        targets = {identity(place) for place in places}
        if None in targets:
            return False
        for key in ids:
            e = self.evidence.get(key)
            if (e is None or not e.source or e.status != 'HIT' or e.date != day
                    or e.collected_at is None or e.expires_at is None
                    or not e.collected_at <= self.checked_at < e.expires_at
                    or not targets.issubset({identity(p) for p in e.places})):
                return False
        return True

    def real(self, ids):
        return self.origin == 'REAL' and all(self.evidence[key].data_origin == 'REAL'
            and all(p.provider != 'fixture' for p in self.evidence[key].places) for key in ids)

    def openings(self, stop, day):
        midnight = datetime.combine(day, time(), timezone(timedelta(hours=8)))
        return [x for x in self.facts.openings if identity(x.place_ref) == identity(stop.place_ref)
                and x.date == day and self.supports(x.evidence_ids, [stop.place_ref], day)
                and all(midnight <= w.start_at < w.end_at <= midnight+timedelta(days=1) for w in x.windows)]

    def routes(self, first, second, day, mode):
        return [x for x in self.facts.routes if identity(x.from_place) == identity(first.place_ref)
                and identity(x.to_place) == identity(second.place_ref) and x.date == day and x.mode == mode
                and self.supports(x.evidence_ids, [first.place_ref, second.place_ref], day)]

    def opening_facts(self, stop, day):
        return resolve_openings(self.openings(stop, day))

    def route_facts(self, first, second, day, leg):
        return resolve_routes(self.routes(first, second, day, leg.mode), leg)


@dataclass(frozen=True)
class ResolvedFacts:
    """Keep applicable observations separate from their explicit conclusions.

    Unknown values remain observations/gaps, never contradictory claims. The
    caller-owned Facts bundle also retains unavailable/unmatched observations.
    """
    observations: tuple
    conclusions: tuple
    unknown: tuple
    conflict: bool

    @property
    def evidence_ids(self):
        rows = self.conclusions + tuple(x for x in self.observations if x.status == 'CONFLICT')
        return sorted({key for row in rows for key in row.evidence_ids}, key=str)


def resolve_openings(observations):
    rows = tuple(observations)
    conclusions = tuple(x for x in rows if x.status == 'CLOSED' or (x.status == 'OPEN' and x.windows))
    unknown = tuple(x for x in rows if x.status == 'UNKNOWN' or (x.status == 'OPEN' and not x.windows))
    conflict = any(x.status == 'CONFLICT' for x in rows) or len({opening_signature(x) for x in conclusions}) > 1
    return ResolvedFacts(rows, conclusions, unknown, conflict)


def resolve_routes(observations, leg):
    rows = tuple(observations)
    conclusions = tuple(x for x in rows if x.status == 'KNOWN' and x.duration_minutes is not None)
    unknown = tuple(x for x in rows if x.status == 'UNKNOWN' or (x.status == 'KNOWN' and x.duration_minutes is None))
    durations = {x.duration_minutes for x in conclusions}
    # A stale numeric field on UNKNOWN/NOT_CHECKED is not a planning claim.
    claimed = leg.duration_minutes if leg.status == 'VERIFIED' else None
    conflict = (leg.status == 'CONFLICT' or any(x.status == 'CONFLICT' for x in rows)
                or len(durations) > 1 or (claimed is not None and any(x != claimed for x in durations)))
    return ResolvedFacts(rows, conclusions, unknown, conflict)


def opening_signature(row):
    return row.status, tuple(sorted((w.start_at.timestamp(), w.end_at.timestamp()) for w in row.windows))


def covers(row, start, end):
    return row.status == 'OPEN' and any(w.start_at <= start and end <= w.end_at for w in row.windows)
