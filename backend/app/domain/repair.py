"""Conservative bounded mechanical repair. No content/model decisions."""
from datetime import datetime, time, timedelta
from typing import Literal

from pydantic import Field

from app.domain.contracts import StrictModel, Itinerary, VerificationReport, RouteLeg, Cost
from app.domain.facts import FactIndex, covers, identity
from app.domain.validation import HANGZHOU, InvalidRequest, inputs
from app.domain.verify import fingerprint, stable_id, verify


class Change(StrictModel):
    kind: Literal['SHIFT', 'REMOVE_DUPLICATE', 'ROUTE_UNKNOWN']
    path: str
    before: dict
    after: dict


class RepairRound(StrictModel):
    round: int
    changes: list[Change]
    before_report: VerificationReport
    after_report: VerificationReport


class RepairResult(StrictModel):
    itinerary: Itinerary
    before_report: VerificationReport
    after_report: VerificationReport
    rounds: list[RepairRound] = Field(max_length=2)
    stop_reason: Literal['NO_CHANGE', 'NEEDS_DECISION', 'REPEATED_STATE', 'ROUND_LIMIT', 'STRUCTURE_RESOLVED']


def safe_window(index, stop, day, start, end, requirements):
    midnight = datetime.combine(day.date, time(), HANGZHOU)
    if not max(midnight, requirements.arrival_at) <= start < end <= min(midnight + timedelta(days=1), requirements.departure_at):
        return False
    if stop.kind != 'VISIT':
        return True
    opening = index.opening_facts(stop, day.date)
    return (bool(opening.conclusions) and not opening.conflict
            and all(covers(x, start, end) for x in opening.conclusions))


def equivalent(first, second):
    if first.kind != 'VISIT' or second.kind != 'VISIT' or first.place_ref is None:
        return False
    if first.costs or second.costs or identity(first.place_ref) != identity(second.place_ref):
        return False
    a, b = first.model_dump(mode='json'), second.model_dump(mode='json')
    for item in (a, b):
        for key in ('stop_id', 'start_at', 'end_at'):
            item.pop(key)
    return a == b


def remove_duplicates(plan, changes):
    ids = [s.stop_id for d in plan.days for s in d.stops]
    if len(ids) != len(set(ids)):
        return
    for i, day in enumerate(plan.days):
        old_legs = list(day.route_legs)
        remove = set()
        for j, stop in enumerate(day.stops):
            if any(equivalent(first, stop) for first in day.stops[:j]):
                # Do not select a new transport mode across a join.
                incident = [x.mode for x in old_legs if x.from_stop_id == stop.stop_id or x.to_stop_id == stop.stop_id]
                costs = [x for x in old_legs if (x.from_stop_id == stop.stop_id or x.to_stop_id == stop.stop_id) and x.costs]
                if len(set(incident)) <= 1 and not costs:
                    remove.add(j)
        if not remove:
            continue
        kept = [x for j, x in enumerate(day.stops) if j not in remove]
        new_legs = []
        for first, second in zip(kept, kept[1:]):
            existing = [x for x in old_legs if x.from_stop_id == first.stop_id and x.to_stop_id == second.stop_id]
            if len(existing) == 1:
                new_legs.append(existing[0])
                continue
            old_modes = {x.mode for x in old_legs}
            if len(old_modes) != 1:
                # Unsafe to choose a mode or discard contradictory route input.
                break
            leg = RouteLeg(leg_id=stable_id(f'repaired-leg/{first.stop_id}/{second.stop_id}'),
                from_stop_id=first.stop_id, to_stop_id=second.stop_id, mode=next(iter(old_modes)),
                duration_minutes=None, distance_meters=None, status='UNKNOWN', evidence_ids=[],
                costs=[Cost(category='local_transport', amount_minor=None, currency='CNY', basis='PER_PERSON', status='UNKNOWN', evidence_ids=[])])
            new_legs.append(leg)
        if len(new_legs) != len(kept) - 1:
            continue
        for j in sorted(remove):
            changes.append(Change(kind='REMOVE_DUPLICATE', path=f'/days/{i}/stops/{j}', before=day.stops[j].model_dump(mode='json'), after={}))
        if [x.model_dump() for x in old_legs] != [x.model_dump() for x in new_legs]:
            changes.append(Change(kind='ROUTE_UNKNOWN', path=f'/days/{i}/route_legs',
                before={'items': [x.model_dump(mode='json') for x in old_legs]}, after={'items': [x.model_dump(mode='json') for x in new_legs]}))
        day.stops, day.route_legs = kept, new_legs


def shift(plan, index, changes):
    for i, day in enumerate(plan.days):
        for j, stop in enumerate(day.stops):
            earliest = plan.requirements.arrival_at
            if j:
                previous = day.stops[j-1]
                legs = [x for x in day.route_legs if x.from_stop_id == previous.stop_id and x.to_stop_id == stop.stop_id]
                if len(legs) != 1 or legs[0].status != 'VERIFIED' or legs[0].duration_minutes is None:
                    continue
                leg = legs[0]
                facts = index.route_facts(previous, stop, day.date, leg)
                if not facts.conclusions or facts.conflict:
                    continue
                earliest = max(earliest, previous.end_at + timedelta(minutes=leg.duration_minutes))
            if stop.start_at >= earliest or stop.end_at <= stop.start_at:
                continue
            end = earliest + (stop.end_at - stop.start_at)
            if not safe_window(index, stop, day, earliest, end, plan.requirements):
                continue
            before = {'start_at': stop.start_at.isoformat(), 'end_at': stop.end_at.isoformat()}
            stop.start_at, stop.end_at = earliest, end
            changes.append(Change(kind='SHIFT', path=f'/days/{i}/stops/{j}', before=before,
                after={'start_at': earliest.isoformat(), 'end_at': end.isoformat()}))


def repair(itinerary, facts, checked_at, *, max_rounds=2, id_factory=None):
    if type(max_rounds) is not int or not 0 <= max_rounds <= 2:
        raise InvalidRequest(['/max_rounds'])
    plan, bundle, now = inputs(itinerary, facts, checked_at)
    report = verify(plan, bundle, now, id_factory=id_factory)
    before, rounds, seen = report, [], {fingerprint(plan)}
    reason = 'ROUND_LIMIT'
    for number in range(1, max_rounds + 1):
        candidate, changes = plan.model_copy(deep=True), []
        remove_duplicates(candidate, changes)
        before_shift = candidate.model_copy(deep=True)
        shift_changes = []
        shift(candidate, FactIndex(bundle, now, candidate.data_origin), shift_changes)
        after = verify(candidate, bundle, now, id_factory=id_factory)
        previous = verify(before_shift, bundle, now, id_factory=id_factory)
        def errors(value):
            return {(x.rule_code, path) for x in value.issues if x.axis == 'STRUCTURE' and x.severity == 'ERROR' for path in x.paths}
        if errors(after) - errors(previous):
            candidate, after = before_shift, previous
        else:
            changes.extend(shift_changes)
        candidate.cost_summary = after.cost_summary.model_copy(deep=True)
        state = fingerprint(candidate)
        if not changes:
            reason = 'NEEDS_DECISION' if after.structure_status == 'FAIL' else 'NO_CHANGE'
            plan, report = candidate, after
            break
        if state in seen:
            reason = 'REPEATED_STATE'
            break
        seen.add(state)
        rounds.append(RepairRound(round=number, changes=changes, before_report=report, after_report=after))
        plan, report = candidate, after
        if report.structure_status != 'FAIL':
            reason = 'STRUCTURE_RESOLVED'
            break
    # Even max_rounds=0 returns a correct summary without changing caller data.
    plan.cost_summary = report.cost_summary.model_copy(deep=True)
    return RepairResult(itinerary=plan, before_report=before, after_report=report, rounds=rounds, stop_reason=reason)
