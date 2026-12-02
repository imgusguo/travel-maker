"""Use owned provider results to ground candidate names and adjacent routes."""
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid5

from app.domain.contracts import Cost, CostSummary, Itinerary, PlaceRef, RouteLeg, TripDay, TripStop
from app.domain.facts import Facts
from app.domain.validation import HANGZHOU
from app.execution.contracts import ExecutionRejected
from app.providers.domain_facts import opening_unknown, route_facts
from app.providers.security import scoped_place
from app.planning.store import PlanningFailure


@dataclass(frozen=True)
class PlaceLookup:
    place: PlaceRef | None
    detail: object = None


class Grounding:
    def __init__(self, executor, ctx, origin):
        self.executor, self.ctx, self.origin = executor, ctx, origin
        self.places = {}
        self.routes = {}
        self.observations = []
        self.references = set()
        self.outcomes = []

    async def tool(self, operation, params, subject):
        if operation not in self.ctx.allowed:
            self.outcomes.append({'operation': operation, 'subject': subject, 'status': 'unavailable'})
            return None
        try:
            result = await self.executor.execute(self.ctx, operation, params)
        except ExecutionRejected as exc:
            if operation != 'extract_web_content' or exc.code != 'INVALID_REQUEST':
                raise
            self.outcomes.append({'operation': operation, 'subject': subject, 'status': 'url_rejected'})
            return None
        self.outcomes.append({'operation': operation, 'subject': subject, 'status': result.status,
                              'error': result.error.code if result.error else None,
                              'evidence_id': str(result.evidence_id) if result.evidence_id else None})
        if result.evidence_id:
            self.references.add(result.evidence_id)
        return result

    async def research(self):
        found = await self.tool('search_web_guides', {'query': '杭州 旅游 景点 官方开放 交通', 'max_results': 3}, '杭州')
        if not found or found.status != 'hit':
            return
        sources = found.data['items']
        for item in sources:
            self.observations.append((found.evidence_id, {'kind': 'search_hit', 'url': item['url'],
                'title': item['title'], 'snippet': (item['snippet'] or '')[:450]}))
        urls = list(dict.fromkeys(item['url'] for item in sources))[:3]
        extracted = await self.tool('extract_web_content', {'urls': urls}, 'selected_search_results')
        if extracted and extracted.status == 'hit':
            for item in extracted.data['items']:
                if item['status'] != 'hit':
                    self.outcomes.append({'operation': 'extract_web_content_item', 'status': item['status'],
                                          'error': item['error']})
                self.observations.append((extracted.evidence_id, {
                    'kind': 'web_excerpt', 'url': item['url'], 'status': item['status'],
                    'content': (item['content'] or '')[:800], 'error': item['error'],
                }))

    async def place(self, day, label):
        key = (day, label)
        if key in self.places:
            return self.places[key]
        result = await self.tool('search_places', {'query': label}, label)
        resolved = PlaceLookup(None)
        if result and result.status == 'hit':
            matches = {item['place_id']: item for item in result.data['items'] if scoped_place(item)
                       and (item['name'] or '').strip().casefold() == label.strip().casefold()}
            if len(matches) == 1:
                pid = next(iter(matches))
                place = PlaceRef(provider='amap', place_id=pid)
                detail = await self.tool('get_place_details', {'place_id': pid}, label)
                resolved = PlaceLookup(place, detail if detail and detail.status == 'hit' else None)
                self.observations.append((result.evidence_id, {'kind': 'place_match', 'label': label,
                    'place_id': pid, 'opening': None, 'price_minor': None}))
            else:
                self.outcomes.append({'operation': 'resolve_place', 'subject': label,
                                      'status': 'ambiguous' if matches else 'no_exact_match'})
        self.places[key] = resolved
        return resolved

    async def route(self, day, first, second, mode, departure):
        if first is None or second is None or first == second:
            return None
        key = (day, first.place_id, second.place_id, mode, departure)
        if key not in self.routes:
            result = await self.tool('get_route', {'from_place_id': first.place_id, 'to_place_id': second.place_id,
                'mode': mode, 'date': str(day), 'time': departure}, f'{first.place_id}/{second.place_id}')
            self.routes[key] = result if result and result.status == 'hit' else None
            if self.routes[key]:
                self.observations.append((result.evidence_id, {'kind': 'route', **result.data}))
        return self.routes[key]

    async def check_outline(self, requirements, outline):
        verify_outline(requirements, outline)
        for day in outline.days:
            date = requirements.start_date + timedelta(days=day.day_index - 1)
            places = [(await self.place(date, label)).place for label in day.labels]
            for first, second in zip(places, places[1:]):
                await self.route(date, first, second, day.mode, '11:00')

    async def assemble(self, requirements, title, drafts):
        days, evidence, openings, routes = [], {}, [], []
        for index, draft in enumerate(drafts, 1):
            day = requirements.start_date + timedelta(days=index - 1)
            if len(draft.connections) != len(draft.stops) - 1:
                raise PlanningFailure('INVALID_MODEL_OUTPUT')
            stops = []
            for position, item in enumerate(draft.stops):
                lookup = await self.place(day, item.label) if item.kind != 'REST' else PlaceLookup(None)
                facts = opening_unknown(lookup.detail, lookup.place.model_dump(), day, data_origin=self.origin) if lookup.detail else Facts()
                evidence.update({entry.evidence_id: entry for entry in facts.evidence})
                openings.extend(facts.openings)
                estimates = [cost(quote.category, quote.amount_minor) for quote in item.costs]
                category = {'VISIT': 'attractions', 'MEAL': 'meals'}.get(item.kind)
                if category and not any(entry.category == category for entry in estimates):
                    estimates.append(cost(category, None))
                stops.append(TripStop(stop_id=uuid5(self.ctx.run_id, f'{index}/stop/{position}'),
                    kind=item.kind, label=item.label, place_ref=lookup.place, environment=item.environment,
                    start_at=item.start_at, end_at=item.end_at, costs=estimates, evidence_ids=[
                        entry.evidence_id for entry in facts.evidence], recommendation_evidence_ids=list(dict.fromkeys(
                            key for key, text in self.observations if text['kind'] == 'web_excerpt'
                            and text['status'] == 'hit' and item.label in text['content']))[:20]))
            legs = []
            for position, (first, second, leg) in enumerate(zip(stops, stops[1:], draft.connections)):
                if leg.mode not in requirements.travel_modes:
                    raise PlanningFailure('INVALID_MODEL_OUTPUT')
                result = await self.route(day, first.place_ref, second.place_ref, leg.mode,
                                          first.end_at.astimezone(HANGZHOU).strftime('%H:%M'))
                facts = route_facts(result, first.place_ref.model_dump(), second.place_ref.model_dump(),
                                    day, data_origin=self.origin) if result else Facts()
                evidence.update({entry.evidence_id: entry for entry in facts.evidence})
                routes.extend(facts.routes)
                duration = facts.routes[0].duration_minutes if facts.routes else None
                legs.append(RouteLeg(leg_id=uuid5(self.ctx.run_id, f'{index}/leg/{position}'),
                    from_stop_id=first.stop_id, to_stop_id=second.stop_id, mode=leg.mode, duration_minutes=duration,
                    distance_meters=result.data['distance_meters'] if result else None,
                    status='VERIFIED' if duration is not None else 'UNKNOWN',
                    costs=[cost('local_transport', None if leg.mode == 'taxi' else leg.estimate_minor)],
                    evidence_ids=[entry.evidence_id for entry in facts.evidence]))
            days.append(TripDay(day_index=index, date=day, stops=stops, route_legs=legs))
        plan = Itinerary(schema_version='p0.v1', title=title, requirements=requirements, days=days,
                         cost_summary=CostSummary(known_minor=0, estimated_minor=0, unknown_item_count=0,
                                                  currency='CNY', basis='PER_PERSON'), data_origin=self.origin)
        return plan, Facts(evidence=list(evidence.values()), openings=openings, routes=routes)


def verify_outline(requirements, outline):
    if ([day.day_index for day in outline.days] != list(range(1, requirements.days + 1)) or
            any(day.mode not in requirements.travel_modes for day in outline.days)):
        raise PlanningFailure('INVALID_MODEL_OUTPUT')


def cost(category, estimate):
    return Cost(category=category, amount_minor=estimate, currency='CNY', basis='PER_PERSON',
                status='ESTIMATED' if estimate is not None else 'UNKNOWN', evidence_ids=[])
