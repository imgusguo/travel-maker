"""Deterministic whole-itinerary rules. No I/O, wall clock, or trusted input report."""
import hashlib
import json
from datetime import datetime, time, timedelta
from uuid import NAMESPACE_URL, uuid5

from app.domain.contracts import Issue, VerificationReport
from app.domain.costs import summarize
from app.domain.facts import FactIndex, covers, identity
from app.domain.validation import HANGZHOU, inputs


def canonical(value):
    if hasattr(value, 'model_dump'):
        value = value.model_dump(mode='json')
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def stable_id(name):
    return uuid5(NAMESPACE_URL, 'travel-maker/p0.v1/' + name)


def verify(itinerary, facts, checked_at, *, id_factory=None):
    plan, bundle, now = inputs(itinerary, facts, checked_at)
    make_id = id_factory or stable_id
    index = FactIndex(bundle, now, plan.data_origin)
    issues, unverified = [], set()
    supported = 0
    valid_legs = set()

    def add(code, paths, axis='STRUCTURE', severity='ERROR', evidence=()):
        paths = sorted(set(paths))
        evidence = sorted(set(evidence), key=str)
        for offset in range(0, max(len(paths), len(evidence)), 10):
            part, refs = paths[offset:offset+10] or paths[:1], evidence[offset:offset+10]
            issues.append(Issue(issue_id=make_id(canonical([code, axis, part])), axis=axis, severity=severity,
                                rule_code=code, paths=part, message=code.replace('_', ' ').capitalize(), evidence_ids=refs))
        if axis == 'FACT' and severity != 'INFO':
            unverified.add(f'{code}: see issue paths')

    r = plan.requirements
    if len(plan.days) != r.days:
        add('DAY_MISMATCH', ['/days'])
    seen_ids, seen_places, seen_leg_ids = {}, {}, set()
    for i, day in enumerate(plan.days):
        root = f'/days/{i}'
        expected_date = r.start_date + timedelta(days=i)
        if day.date != expected_date or day.day_index != i + 1:
            add('DAY_MISMATCH', [root + '/date', root + '/day_index'])
        midnight = datetime.combine(day.date, time(), HANGZHOU)
        next_midnight = midnight + timedelta(days=1)
        for j, stop in enumerate(day.stops):
            path = f'{root}/stops/{j}'
            if stop.stop_id in seen_ids:
                add('DUPLICATE_STOP_ID', [seen_ids[stop.stop_id], path + '/stop_id'])
            seen_ids[stop.stop_id] = path + '/stop_id'
            if stop.start_at >= stop.end_at:
                add('INVALID_STOP_TIME', [path + '/start_at', path + '/end_at'])
            if not midnight <= stop.start_at < stop.end_at <= next_midnight:
                add('OUTSIDE_DAY', [path + '/start_at', path + '/end_at'])
            if stop.start_at < r.arrival_at or stop.end_at > r.departure_at:
                add('OUTSIDE_TRAVEL_WINDOW', [path + '/start_at', path + '/end_at'])
            if j and stop.start_at < day.stops[j-1].start_at:
                add('INVALID_STOP_TIME', [path + '/start_at'])
            for k, earlier in enumerate(day.stops[:j]):
                if max(earlier.start_at, stop.start_at) < min(earlier.end_at, stop.end_at):
                    add('TIME_OVERLAP', [f'{root}/stops/{k}/end_at', path + '/start_at'])
            if stop.kind == 'VISIT':
                place = identity(stop.place_ref)
                if place is None:
                    add('PLACE_UNKNOWN', [path + '/place_ref'], 'FACT', 'WARNING')
                elif place in seen_places:
                    add('DUPLICATE_PLACE', [seen_places[place], path + '/place_ref'])
                else:
                    seen_places[place] = path + '/place_ref'
                opening_facts = index.opening_facts(stop, day.date)
                openings = opening_facts.conclusions
                if opening_facts.conflict:
                    add('OPENING_CONFLICT', [path], 'FACT', 'ERROR', opening_facts.evidence_ids)
                elif not openings:
                    add('OPENING_UNKNOWN', [path], 'FACT', 'WARNING')
                elif openings[0].status == 'CLOSED':
                    add('PLACE_CLOSED', [path], 'FACT', 'ERROR', opening_facts.evidence_ids)
                elif not covers(openings[0], stop.start_at, stop.end_at):
                    add('OUTSIDE_OPENING_HOURS', [path + '/start_at', path + '/end_at'], 'FACT', 'ERROR', opening_facts.evidence_ids)
                else:
                    supported += 1
                    if opening_facts.unknown or not all(index.real(x.evidence_ids) for x in openings):
                        add('OPENING_UNKNOWN', [path], 'FACT', 'WARNING')
            for k, cost in enumerate(stop.costs):
                if cost.status != 'UNKNOWN' and cost.category in r.budget.included_categories:
                    add('COST_UNVERIFIED', [f'{path}/costs/{k}'], 'FACT', 'WARNING')

        pairs = {(a.stop_id, b.stop_id): k for k, (a, b) in enumerate(zip(day.stops, day.stops[1:]))}
        matched = {}
        invalid_legs = set()
        for j, leg in enumerate(day.route_legs):
            pair, path = (leg.from_stop_id, leg.to_stop_id), f'{root}/route_legs/{j}'
            if pair not in pairs or leg.leg_id in seen_leg_ids:
                add('ROUTE_LINK_INVALID', [path])
                invalid_legs.add(j)
            matched.setdefault(pair, []).append(j)
            seen_leg_ids.add(leg.leg_id)
        walk, incomplete = 0, bool(invalid_legs)
        for pair, k in pairs.items():
            positions = matched.get(pair, [])
            first, second = day.stops[k:k+2]
            if len(positions) != 1:
                incomplete = True
                if positions:
                    add('ROUTE_LINK_INVALID', [f'{root}/route_legs/{j}' for j in positions])
                add('ROUTE_UNKNOWN', [root + '/route_legs'], 'FACT', 'WARNING')
                continue
            j = positions[0]
            leg, path = day.route_legs[j], f'{root}/route_legs/{j}'
            if j in invalid_legs:
                incomplete = True
                add('ROUTE_UNKNOWN', [path], 'FACT', 'WARNING')
                continue
            valid_legs.add((i, j))
            route_facts = index.route_facts(first, second, day.date, leg)
            conflict = route_facts.conflict
            duration = leg.duration_minutes
            usable = duration is not None and leg.status == 'VERIFIED' and not conflict
            if conflict:
                add('ROUTE_CONFLICT', [path], 'FACT', 'ERROR', route_facts.evidence_ids)
            if not usable:
                incomplete = True
            else:
                supported += 1  # A supplied planning duration is partial mathematical coverage, not provider certification.
                if first.end_at + timedelta(minutes=duration) > second.start_at:
                    add('ROUTE_GAP_TOO_SHORT', [path + '/duration_minutes', f'{root}/stops/{k+1}/start_at'])
                if leg.mode == 'walk':
                    walk += duration
            real_route = (usable and bool(route_facts.conclusions) and not route_facts.unknown
                          and all(index.real(x.evidence_ids) for x in route_facts.conclusions))
            if not real_route:
                add('ROUTE_UNKNOWN', [path], 'FACT', 'WARNING')
                # Numeric planning estimates do not prove the walking limit against unknown facts.
                incomplete = True
            for c, cost in enumerate(leg.costs):
                if cost.status != 'UNKNOWN' and cost.category in r.budget.included_categories:
                    add('COST_UNVERIFIED', [f'{path}/costs/{c}'], 'FACT', 'WARNING')
        if r.constraints.max_walk_minutes_per_day is not None:
            if walk > r.constraints.max_walk_minutes_per_day:
                add('WALK_LIMIT_EXCEEDED', [root + '/route_legs'])
            if incomplete:
                add('WALK_INCOMPLETE', [root + '/route_legs'], 'FACT', 'WARNING')

    for i, label in enumerate(r.constraints.must_visit):
        candidates = {identity(stop.place_ref) for day in plan.days for stop in day.stops
                      if stop.kind == 'VISIT' and stop.label == label and stop.place_ref is not None}
        mappings = [x for x in bundle.must_visit if x.label == label and
                    index.supports(x.evidence_ids, [x.place_ref], x.date) and any(d.date == x.date for d in plan.days)]
        candidates.update(identity(x.place_ref) for x in mappings)
        path = f'/requirements/constraints/must_visit/{i}'
        if len(candidates) > 1:
            add('MUST_VISIT_AMBIGUOUS', [path])
        elif not candidates or next(iter(candidates)) not in seen_places:
            add('MUST_VISIT_MISSING', [path])

    summary = summarize(plan, valid_legs)
    if summary.known_minor + summary.estimated_minor > r.budget.amount_minor:
        add('BUDGET_EXCEEDED', ['/cost_summary'])
    if summary.unknown_item_count:
        add('BUDGET_INCOMPLETE', ['/cost_summary'], severity='WARNING')
    unverified.update(['Lodging transfers', 'Arrival and departure transfers', 'Complete opening and reservation rules',
                       'Ticket types and per-person price allocation', 'Weather: no queried weather fact'])
    if plan.data_origin == 'FIXTURE' or any(e.data_origin == 'FIXTURE' for e in bundle.evidence):
        unverified.add('FIXTURE: algorithm data, not real provider verification')
    # Bounded public shape without dropping violations: group paths in chunks.
    grouped = {}
    for issue in issues:
        key = (issue.axis, issue.severity, issue.rule_code)
        paths, evidence = grouped.setdefault(key, (set(), set()))
        paths.update(issue.paths)
        evidence.update(issue.evidence_ids)
    issues = []
    for (axis, severity, code), (paths, evidence) in sorted(grouped.items()):
        paths, evidence = sorted(paths), sorted(evidence, key=str)
        for offset in range(0, max(len(paths), len(evidence)), 10):
            part = paths[offset:offset+10] or paths[:1]
            refs = evidence[offset:offset+10]
            issues.append(Issue(issue_id=make_id(canonical([code, axis, part, [str(x) for x in refs]])),
                axis=axis, severity=severity, rule_code=code, paths=part,
                message=code.replace('_', ' ').capitalize(), evidence_ids=refs))
    issues.sort(key=lambda x: (x.axis, {'ERROR': 0, 'WARNING': 1, 'INFO': 2}[x.severity], x.rule_code, x.paths))
    structural = [x.severity for x in issues if x.axis == 'STRUCTURE']
    factual = [x for x in issues if x.axis == 'FACT']
    structure = 'FAIL' if 'ERROR' in structural else 'WARN' if 'WARNING' in structural else 'PASS'
    fact = ('CONFLICT' if any(x.severity == 'ERROR' for x in factual) else
            'VERIFIED' if not factual and supported and plan.data_origin == 'REAL' else 'PARTIAL' if supported else 'UNKNOWN')
    return VerificationReport(report_id=make_id('report/' + fingerprint([plan.model_dump(mode='json'), bundle.model_dump(mode='json'), now.isoformat()])),
        engine_version='p0.v1', checked_at=now, structure_status=structure, fact_status=fact,
        issues=issues, unverified_items=sorted(unverified), cost_summary=summary)
