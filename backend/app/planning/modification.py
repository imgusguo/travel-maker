"""Apply local replacements to stable slots and reconstruct whole-plan facts."""
from uuid import UUID, uuid5

from app.business.routes import evidence_references
from app.domain.contracts import RouteLeg, TripStop
from app.domain.facts import Facts
from app.domain.validation import HANGZHOU
from app.execution.contracts import ToolResult
from app.execution.ledger import utcnow
from app.planning.grounding import PlaceLookup, cost
from app.planning.store import PlanningFailure
from app.providers.domain_facts import opening_unknown, route_facts
from app.providers.security import scoped_place


def compact_stop(stop):
    value = stop.model_dump(mode='json',
        include={'stop_id', 'label', 'kind', 'environment', 'start_at', 'end_at', 'place_ref'})
    value['costs'] = [{'cost_index': index, **item.model_dump(
        mode='json', include={'category', 'amount_minor', 'status'})} for index, item in enumerate(stop.costs)]
    return value


def place_environment(lookup):
    if lookup.detail and lookup.detail.expires_at and lookup.detail.expires_at > utcnow():
        for item in lookup.detail.data['items']:
            if item['place_id'] == lookup.place.place_id and scoped_place(item):
                return item.get('environment', 'UNKNOWN')
    return 'UNKNOWN'


def departure(stop):
    return stop.end_at.astimezone(HANGZHOU).strftime('%H:%M')


def route_inputs(first, second):
    return (first.place_ref or (first.kind, first.label),
            second.place_ref or (second.kind, second.label), departure(first))


def patch_costs(previous, quotes):
    result = list(previous)
    touched = set()
    additions = {}
    for quote in quotes:
        index = quote.cost_index
        replacement = cost(quote.category, quote.amount_minor)
        if index is None:
            matches = [position for position, entry in enumerate(previous) if entry.category == quote.category]
            if len(matches) > 1:
                raise PlanningFailure('CLARIFICATION_REQUIRED', ['同一类别有多笔费用，请确认要修改哪一笔。'])
            if not matches:
                if quote.category in additions:
                    raise PlanningFailure('INVALID_MODEL_OUTPUT')
                additions[quote.category] = replacement
                continue
            index = matches[0]
        if index >= len(previous) or previous[index].category != quote.category or index in touched:
            raise PlanningFailure('INVALID_MODEL_OUTPUT')
        touched.add(index)
        entry = previous[index]
        if (entry.amount_minor, entry.status) != (replacement.amount_minor, replacement.status):
            result[index] = replacement
    return [*result, *additions.values()]


async def apply_day(day, edits, requirements, grounding):
    originals = {stop.stop_id: stop for stop in day.stops}
    replacement_ids = {item.stop_id for item in edits}
    if not replacement_ids <= originals.keys() or len(replacement_ids) != len(edits):
        raise PlanningFailure('INVALID_MODEL_OUTPUT')

    replacements = {}
    for item in edits:
        old = originals[item.stop_id]
        if item.label == old.label and item.kind == old.kind:
            costs = patch_costs(old.costs, item.costs)
            if (item.start_at, item.end_at, costs) != (old.start_at, old.end_at, old.costs):
                replacements[item.stop_id] = old.model_copy(
                    update={'start_at': item.start_at, 'end_at': item.end_at, 'costs': costs})
            continue

        values = item.model_dump(exclude={'costs', 'environment'})
        if any(quote.cost_index is not None for quote in item.costs):
            raise PlanningFailure('INVALID_MODEL_OUTPUT')
        costs = [cost(quote.category, quote.amount_minor) for quote in item.costs]
        category = {'VISIT': 'attractions', 'MEAL': 'meals'}.get(item.kind)
        if category and not any(entry.category == category for entry in costs):
            costs.append(cost(category, None))
        place = await grounding.place(day.date, item.label) if item.kind != 'REST' else PlaceLookup(None)
        environment = place_environment(place)
        if item.environment != 'UNKNOWN' and environment == 'UNKNOWN':
            grounding.outcomes.append({'operation': 'place_environment', 'subject': item.label, 'status': 'unknown'})
        replacements[item.stop_id] = TripStop(**values, environment=environment, place_ref=place.place, costs=costs,
            evidence_ids=[place.detail.evidence_id] if place.detail else [], recommendation_evidence_ids=[])

    if not replacements:
        return day
    stops = [replacements.get(stop.stop_id, stop) for stop in day.stops]
    existing = {(leg.from_stop_id, leg.to_stop_id): leg for leg in day.route_legs}
    legs = []
    for first, second in zip(stops, stops[1:]):
        pair = (first.stop_id, second.stop_id)
        prior = existing.get(pair)
        if route_inputs(first, second) == route_inputs(originals[pair[0]], originals[pair[1]]):
            if prior is not None:
                legs.append(prior)
            continue

        mode = prior.mode if prior else requirements.travel_modes[0]
        first_ref = await route_place(day.date, first, grounding)
        second_ref = await route_place(day.date, second, grounding)
        result = await grounding.route(day.date, first_ref, second_ref, mode, departure(first))
        duration = result.data['duration_minutes'] if result else None
        legs.append(RouteLeg(leg_id=prior.leg_id if prior else uuid5(grounding.ctx.run_id, f'{pair[0]}/{pair[1]}'),
            from_stop_id=first.stop_id, to_stop_id=second.stop_id, mode=mode, duration_minutes=duration,
            distance_meters=result.data['distance_meters'] if result else None,
            status='VERIFIED' if duration is not None else 'UNKNOWN',
            costs=[cost('local_transport', None)], evidence_ids=[result.evidence_id] if result else []))
    return day.model_copy(update={'stops': stops, 'route_legs': legs})


async def route_place(day, stop, grounding):
    # The executor authorizes endpoints using scoped place observations in this run.
    if stop.place_ref is None:
        return None
    observed = await grounding.place(day, stop.label)
    return observed.place if observed.place == stop.place_ref else None


def referenced_evidence(plan):
    return {UUID(str(key)) for _, key, _ in evidence_references(plan.model_dump(mode='json'))}


def rebuild_facts(plan, rows):
    stored = {row.evidence_id: row for row in rows if row.expires_at is not None}
    evidence, openings, routes = {}, [], []
    taxi_estimate = False
    for day in plan.days:
        stops = {stop.stop_id: stop for stop in day.stops}
        for stop in day.stops:
            if stop.place_ref is None:
                continue
            for key in stop.evidence_ids:
                row = stored.get(key)
                if row is None or row.normalized_json.get('operation') != 'get_place_details':
                    continue
                bundle = opening_unknown(observation(row), stop.place_ref.model_dump(), day.date,
                                         data_origin=row.data_origin)
                evidence.update({item.evidence_id: item for item in bundle.evidence})
                openings.extend(bundle.openings)
        for leg in day.route_legs:
            first, second = stops.get(leg.from_stop_id), stops.get(leg.to_stop_id)
            if first is None or second is None or first.place_ref is None or second.place_ref is None:
                continue
            for key in leg.evidence_ids:
                row = stored.get(key)
                if row is None or row.normalized_json.get('operation') != 'get_route':
                    continue
                bundle = route_facts(observation(row), first.place_ref.model_dump(), second.place_ref.model_dump(),
                                     day.date, data_origin=row.data_origin)
                for route in bundle.routes:
                    if route.mode != leg.mode:
                        continue
                    evidence.update({item.evidence_id: item for item in bundle.evidence})
                    routes.append(route)
                    if (leg.mode == 'taxi' and leg.duration_minutes is not None and
                            leg.duration_minutes == route.duration_minutes and
                            row.normalized_json['data'].get('profile') == 'driving_estimate_not_taxi_dispatch'):
                        taxi_estimate = True
    return Facts(evidence=list(evidence.values()), openings=openings, routes=routes), taxi_estimate


def observation(row):
    return ToolResult(status='hit', data=row.normalized_json['data'], source=row.provider,
        observed_at=row.observed_at, expires_at=row.expires_at, evidence_id=row.evidence_id, error=None)
