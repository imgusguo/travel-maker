"""Pure FIXTURE algorithm tests, not planning/provider business acceptance."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from app.domain.contracts import Itinerary
from app.domain.repair import repair
from app.domain.validation import InvalidRequest, party_size, validate_requirements
from app.domain.verify import verify

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = json.loads((ROOT / 'contracts/fixtures/p0-cases.json').read_text(encoding='utf-8'))
EXAMPLES = {x['id']: x['value'] for x in FIXTURES['examples'] if x['valid']}
NOW = '2026-10-29T02:00:00Z'
CASES = [x for x in FIXTURES['scenarios'] if x['node'] == 'P0-05']


@pytest.fixture
def plan():
    return copy.deepcopy(EXAMPLES['itinerary'])


def codes(report):
    return {x.rule_code for x in report.issues}


def check(plan, facts=None, **kwargs):
    return verify(plan, facts or {}, NOW, **kwargs)


def change(data, path, value):
    parts = path.lstrip('/').split('/')
    obj = data
    for part in parts[:-1]:
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    key = int(parts[-1]) if isinstance(obj, list) else parts[-1]
    obj[key] = copy.deepcopy(value)


def facts_for(plan, origin='FIXTURE'):
    """Explicit normalized facts for mathematical tests; never provider calls."""
    facts = {'evidence': [], 'openings': [], 'routes': []}
    def source(places, day):
        key = str(UUID(int=10000 + len(facts['evidence'])))
        facts['evidence'].append(dict(evidence_id=key, source='fixture:manually-normalized', places=copy.deepcopy(places),
            date=day, collected_at='2026-10-28T00:00:00Z', expires_at='2026-11-05T00:00:00Z', status='HIT', data_origin=origin))
        return [key]
    for day in plan['days']:
        for stop in day['stops']:
            if stop['kind'] == 'VISIT' and stop['place_ref']:
                facts['openings'].append(dict(place_ref=copy.deepcopy(stop['place_ref']), date=day['date'], status='OPEN',
                    windows=[dict(start_at=day['date']+'T09:00:00+08:00', end_at=day['date']+'T18:00:00+08:00')],
                    evidence_ids=source([stop['place_ref']], day['date'])))
        for a, b, leg in zip(day['stops'], day['stops'][1:], day['route_legs']):
            facts['routes'].append(dict(from_place=copy.deepcopy(a['place_ref']), to_place=copy.deepcopy(b['place_ref']),
                date=day['date'], mode=leg['mode'], duration_minutes=leg['duration_minutes'], status='KNOWN',
                evidence_ids=source([a['place_ref'], b['place_ref']], day['date'])))
    return facts


@pytest.mark.parametrize('case', CASES, ids=lambda x:x['case_id'])
def test_nine_fixed_scenarios(case):
    value = copy.deepcopy(EXAMPLES[case['input_ref']])
    for operation in case['changes']:
        assert operation['op'] == 'replace'
        change(value, operation['path'], operation['value'])
    expected = case['expected']
    if case['case_id'] == 'P0-C08':
        with pytest.raises(InvalidRequest) as error:
            validate_requirements(value)
        assert error.value.code == expected['error_code']
        assert error.value.details[0]['path'] == '/party/seniors'
    else:
        report = check(value)
        assert set(expected.get('rule_codes', [])) <= codes(report)
        for field in ('structure_status', 'fact_status'):
            if field in expected:
                assert getattr(report, field) == expected[field]
    assert case['execution_status'] == 'NOT_RUN'


def test_baseline_recompute_and_purity(plan):
    original = copy.deepcopy(plan)
    plan['cost_summary'].update(known_minor=99999, estimated_minor=1, unknown_item_count=0)
    report = check(plan)
    assert report.cost_summary.model_dump() == dict(known_minor=0, estimated_minor=39000, unknown_item_count=3, currency='CNY', basis='PER_PERSON')
    assert check(plan) == report
    assert plan['days'] == original['days']
    assert report.structure_status == 'WARN' and report.fact_status == 'PARTIAL'
    schema = json.loads((ROOT / 'contracts/p0.schema.json').read_text(encoding='utf-8'))
    Draft202012Validator({'$ref':'#/$defs/VerificationReport', '$defs':schema['$defs']}, format_checker=FormatChecker()).validate(report.model_dump(mode='json'))


def test_people_are_not_double_counted(plan):
    plan['requirements']['party'].update(adults=2, children=1, seniors=1)
    assert party_size(plan['requirements']) == 3
    assert check(plan).cost_summary.estimated_minor == 39000  # PER_PERSON, not party-total.


@pytest.mark.parametrize('path,value', [
    ('/requirements/party/adults', True), ('/requirements/party/seniors', 8),
    ('/requirements/days', 4), ('/requirements/timezone', 'UTC'),
    ('/requirements/arrival_at', '2026-11-02T09:00:00'),
    ('/requirements/departure_at', '2026-11-02T08:00:00+08:00'),
    ('/requirements/arrival_at', '2026-11-01T09:00:00+08:00'),
    ('/requirements/departure_at', '2026-11-05T09:00:00+08:00'),
    ('/days/0/stops/0/costs/0/amount_minor', 1.0),
    ('/days/0/stops/0/costs/0/amount_minor', True),
    ('/days/0/stops/0/costs/0/currency', 'USD'),
    ('/days/0/stops/0/costs/0/basis', 'GROUP'),
    ('/days/0/stops/0/costs/0/status', 'UNKNOWN'),
    ('/days/0/stops/0/start_at', '2026-11-02T10:00:00'),
])
def test_invalid_input_safe_location(plan, path, value):
    change(plan, path, value)
    with pytest.raises(InvalidRequest) as error:
        check(plan)
    assert error.value.code == 'INVALID_REQUEST'
    assert any(path.startswith(x['path']) or x['path'].startswith(path) for x in error.value.details)
    assert str(value) not in str(error.value)


@pytest.mark.parametrize('path,value,expected', [
    ('/days/0/day_index', 2, 'DAY_MISMATCH'),
    ('/days/0/date', '2026-11-03', 'DAY_MISMATCH'),
    ('/days/0/stops/1/stop_id', str(UUID(int=110, version=4)), 'DUPLICATE_STOP_ID'),
    ('/days/0/stops/0/end_at', '2026-11-02T10:00:00+08:00', 'INVALID_STOP_TIME'),
    ('/days/0/stops/0/end_at', '2026-11-03T00:00:01+08:00', 'OUTSIDE_DAY'),
    ('/days/0/stops/0/start_at', '2026-11-02T08:59:59+08:00', 'OUTSIDE_TRAVEL_WINDOW'),
    ('/days/2/stops/1/end_at', '2026-11-04T18:00:01+08:00', 'OUTSIDE_TRAVEL_WINDOW'),
])
def test_valid_shape_reports_every_issue(plan, path, value, expected):
    change(plan, path, value)
    report = check(plan)
    assert expected in codes(report) and report.structure_status == 'FAIL'
    assert any(path in x.paths for x in report.issues if x.rule_code == expected)


@pytest.mark.parametrize('start,overlap', [('11:00:00', False), ('10:59:59', True), ('11:00:01', False)])
def test_touching_intervals(plan, start, overlap):
    plan['days'][0]['stops'][1]['start_at'] = f'2026-11-02T{start}+08:00'
    assert ('TIME_OVERLAP' in codes(check(plan))) == overlap


def test_offset_and_midnight(plan):
    a, b = plan['days'][0]['stops']
    a['start_at'], a['end_at'] = '2026-11-02T02:00:00Z', '2026-11-02T03:00:00Z'
    b['start_at'] = '2026-11-02T03:00:00Z'
    b['end_at'] = '2026-11-02T16:00:00Z'  # Local next midnight is a legal end.
    assert not {'TIME_OVERLAP', 'OUTSIDE_DAY'} & codes(check(plan))
    b['end_at'] = '2026-11-02T16:00:01Z'
    assert 'OUTSIDE_DAY' in codes(check(plan))
    a['start_at'] = plan['requirements']['arrival_at']
    plan['days'][2]['stops'][1]['end_at'] = plan['requirements']['departure_at']
    assert 'OUTSIDE_TRAVEL_WINDOW' not in codes(check(plan))


@pytest.mark.parametrize('mode', ['missing', 'wrong', 'duplicate', 'null', 'not_checked', 'conflict', 'short', 'walk'])
def test_route_boundaries(plan, mode):
    day, leg = plan['days'][0], plan['days'][0]['route_legs'][0]
    expected = 'ROUTE_UNKNOWN'
    if mode == 'missing': day['route_legs'] = []
    elif mode == 'wrong': leg['to_stop_id'] = str(UUID(int=999)); expected = 'ROUTE_LINK_INVALID'
    elif mode == 'duplicate': day['route_legs'].append(copy.deepcopy(leg)); expected = 'ROUTE_LINK_INVALID'
    elif mode == 'null': leg.update(status='UNKNOWN', duration_minutes=None)
    elif mode == 'not_checked': leg['status'] = 'NOT_CHECKED'
    elif mode == 'conflict': leg['status'] = 'CONFLICT'; expected = 'ROUTE_CONFLICT'
    elif mode == 'short': leg['duration_minutes'] = 31; expected = 'ROUTE_GAP_TOO_SHORT'
    elif mode == 'walk': leg.update(mode='walk', duration_minutes=61); expected = 'WALK_LIMIT_EXCEEDED'
    report = check(plan)
    assert expected in codes(report)
    assert 'WALK_INCOMPLETE' in codes(report)
    if mode == 'null': assert leg['duration_minutes'] is None


@pytest.mark.parametrize('budget,exceeded', [(39000, False), (38999, True), (39001, False)])
def test_budget_boundary(plan, budget, exceeded):
    plan['requirements']['budget']['amount_minor'] = budget
    report = check(plan)
    assert ('BUDGET_EXCEEDED' in codes(report)) == exceeded
    assert 'BUDGET_INCOMPLETE' in codes(report)


def test_cost_categories_unknown_and_same_amount(plan):
    plan['requirements']['budget']['included_categories'] = ['attractions']
    plan['days'][0]['stops'][1]['costs'][0]['amount_minor'] = 5000
    report = check(plan)
    assert report.cost_summary.estimated_minor == 34000  # Six distinct attraction items: 5+5+5+7+5+7 thousand.
    assert report.cost_summary.unknown_item_count == 0
    cost = plan['days'][0]['stops'][0]['costs'][0]
    cost.update(status='UNKNOWN', amount_minor=None)
    assert check(plan).cost_summary.estimated_minor == 29000
    assert check(plan).cost_summary.unknown_item_count == 1
    assert cost['amount_minor'] is None
    cost.update(status='KNOWN', amount_minor=5000)
    summary = check(plan).cost_summary
    assert summary.known_minor == 5000 and summary.estimated_minor == 29000
    assert 'COST_UNVERIFIED' in codes(check(plan))


def test_meal_explicit_unknown_not_duplicated(plan):
    plan['days'][0]['stops'][0]['costs'].append(dict(category='meals', amount_minor=None, currency='CNY', basis='PER_PERSON', status='UNKNOWN', evidence_ids=[]))
    for _ in range(3):
        assert check(plan).cost_summary.unknown_item_count == 3
    assert len(plan['days'][0]['stops'][0]['costs']) == 2


@pytest.mark.parametrize('same_provider,same_day', [(True, True), (True, False), (False, False)])
def test_duplicate_identity(plan, same_provider, same_day):
    target = plan['days'][0 if same_day else 1]['stops'][1]
    target['place_ref'] = copy.deepcopy(plan['days'][0]['stops'][0]['place_ref'])
    target['label'] = 'Another display name'
    if not same_provider: target['place_ref']['provider'] = 'amap'
    assert ('DUPLICATE_PLACE' in codes(check(plan))) == same_provider


def test_must_visit_exact_identity_and_ambiguity(plan):
    assert not {'MUST_VISIT_MISSING','MUST_VISIT_AMBIGUOUS'} & codes(check(plan))
    plan['requirements']['constraints']['must_visit'] = ['测试景点']
    assert 'MUST_VISIT_MISSING' in codes(check(plan))
    plan['requirements']['constraints']['must_visit'] = ['测试景点A']
    plan['days'][1]['stops'][0]['label'] = '测试景点A'
    assert 'MUST_VISIT_AMBIGUOUS' in codes(check(plan))


@pytest.mark.parametrize('damage', ['absent','expired','future','wrong_place','wrong_date','error','empty_window','unknown','closed','conflict','outside'])
def test_opening_facts(plan, damage):
    facts = facts_for(plan)
    opening, evidence = facts['openings'][0], facts['evidence'][0]
    expected = 'OPENING_UNKNOWN'
    if damage == 'absent': facts['evidence'] = facts['evidence'][1:]
    elif damage == 'expired': evidence['expires_at'] = NOW
    elif damage == 'future': evidence['collected_at'] = '2026-10-30T00:00:00Z'
    elif damage == 'wrong_place': evidence['places'][0]['place_id'] = 'different'
    elif damage == 'wrong_date': evidence['date'] = '2026-11-01'
    elif damage == 'error': evidence['status'] = 'ERROR'
    elif damage == 'empty_window': opening['windows'] = []
    elif damage == 'unknown': opening['status'] = 'UNKNOWN'
    elif damage == 'closed': opening['status'] = 'CLOSED'; expected = 'PLACE_CLOSED'
    elif damage == 'conflict': opening['status'] = 'CONFLICT'; expected = 'OPENING_CONFLICT'
    elif damage == 'outside': opening['windows'][0]['end_at'] = '2026-11-02T10:30:00+08:00'; expected = 'OUTSIDE_OPENING_HOURS'
    report = check(plan, facts)
    assert any(x.rule_code == expected and any(p.startswith('/days/0/stops/0') for p in x.paths) for x in report.issues)
    assert report.fact_status == ('CONFLICT' if damage in ('closed','conflict','outside') else 'PARTIAL')


def test_conflicting_sources_prioritize_error(plan):
    facts = facts_for(plan)
    other = copy.deepcopy(facts['openings'][0]); other['status'] = 'CLOSED'; facts['openings'].append(other)
    assert 'OPENING_CONFLICT' in codes(check(plan, facts))
    route = copy.deepcopy(facts['routes'][0]); route['duration_minutes'] = 999; facts['routes'].append(route)
    assert 'ROUTE_CONFLICT' in codes(check(plan, facts))


@pytest.mark.parametrize('damage', ['expired','object','date','missing','unknown'])
def test_bare_route_status_is_not_evidence(plan, damage):
    facts = facts_for(plan)
    row = facts['routes'][0]
    evidence = next(x for x in facts['evidence'] if x['evidence_id'] == row['evidence_ids'][0])
    if damage == 'expired': evidence['expires_at'] = NOW
    elif damage == 'object': evidence['places'] = [evidence['places'][0]]
    elif damage == 'date': row['date'] = '2026-11-01'
    elif damage == 'missing': row['evidence_ids'] = [str(UUID(int=999))]
    elif damage == 'unknown': row.update(status='UNKNOWN', duration_minutes=None)
    report = check(plan, facts)
    assert any(x.rule_code == 'ROUTE_UNKNOWN' and '/days/0/route_legs/0' in x.paths for x in report.issues)


def test_alias_mapping_and_object_validation(plan):
    facts = facts_for(plan)
    plan['requirements']['constraints']['must_visit'] = ['Exact alias']
    facts['must_visit'] = [dict(label='Exact alias', place_ref=plan['days'][0]['stops'][0]['place_ref'], date='2026-11-02', evidence_ids=facts['openings'][0]['evidence_ids'])]
    assert 'MUST_VISIT_MISSING' not in codes(check(plan, facts))
    facts['must_visit'][0]['place_ref'] = plan['days'][1]['stops'][0]['place_ref']
    assert 'MUST_VISIT_MISSING' in codes(check(plan, facts))


def test_facts_duplicate_key_and_naive_clock_rejected(plan):
    facts = facts_for(plan); facts['evidence'].append(copy.deepcopy(facts['evidence'][0]))
    with pytest.raises(InvalidRequest): check(plan, facts)
    with pytest.raises(InvalidRequest): verify(plan, {}, '2026-10-29T02:00:00')


def test_unknown_is_not_a_conflicting_numeric_claim(plan):
    facts = facts_for(plan)
    plan['days'][0]['route_legs'][0].update(status='UNKNOWN', duration_minutes=None)
    report = check(plan, facts)
    assert 'ROUTE_UNKNOWN' in codes(report) and 'ROUTE_CONFLICT' not in codes(report)


@pytest.mark.parametrize('field', ['source','places','date','collected_at','expires_at','status'])
def test_missing_evidence_fields_are_unknown_not_input_failure(plan, field):
    facts = facts_for(plan)
    facts['evidence'][0].pop(field)
    assert 'OPENING_UNKNOWN' in codes(check(plan, facts))


@pytest.mark.parametrize('field', ['place_ref','date','status','windows','evidence_ids'])
def test_missing_opening_fields_are_unknown(plan, field):
    facts = facts_for(plan)
    facts['openings'][0].pop(field)
    assert 'OPENING_UNKNOWN' in codes(check(plan, facts))


def test_unknown_fact_does_not_conflict_with_known_fact(plan):
    facts = facts_for(plan)
    other = copy.deepcopy(facts['openings'][0]); other['status'] = 'UNKNOWN'; facts['openings'].append(other)
    assert 'OPENING_CONFLICT' not in codes(check(plan, facts))
    facts['routes'][0].pop('duration_minutes')
    assert 'ROUTE_UNKNOWN' in codes(check(plan, facts))


@pytest.mark.parametrize('field', ['from_place','to_place','date','mode','evidence_ids'])
def test_missing_route_fields_are_unknown(plan, field):
    facts = facts_for(plan)
    facts['routes'][0].pop(field)
    assert any(x.rule_code == 'ROUTE_UNKNOWN' and '/days/0/route_legs/0' in x.paths for x in check(plan, facts).issues)


def test_zero_duration_is_not_unknown_or_overlap(plan):
    day = plan['days'][0]
    day['route_legs'][0]['duration_minutes'] = 0
    day['stops'][1]['start_at'] = day['stops'][0]['end_at']
    assert not {'TIME_OVERLAP','ROUTE_GAP_TOO_SHORT'} & codes(check(plan, facts_for(plan)))


def test_no_fact_coverage_cannot_be_verified(plan):
    plan['data_origin'] = 'REAL'
    plan['requirements'].update(days=1, departure_at='2026-11-02T18:00:00+08:00')
    plan['requirements']['constraints']['must_visit'] = []
    plan['requirements']['budget']['included_categories'] = ['lodging']
    plan['days'] = plan['days'][:1]
    plan['days'][0]['stops'] = plan['days'][0]['stops'][:1]
    plan['days'][0]['stops'][0]['kind'] = 'REST'
    plan['days'][0]['route_legs'] = []
    assert check(plan).fact_status == 'UNKNOWN'


def test_wrong_day_opening_window_is_unknown(plan):
    facts = facts_for(plan)
    facts['openings'][0]['windows'][0]['end_at'] = '2026-11-03T18:00:00+08:00'
    assert 'OPENING_UNKNOWN' in codes(check(plan, facts))


def test_structure_failure_cannot_hide_fact_conflict(plan):
    facts = facts_for(plan)
    facts['openings'][0]['status'] = 'CLOSED'
    plan['requirements']['budget']['amount_minor'] = 1
    report = check(plan, facts)
    assert report.structure_status == 'FAIL' and report.fact_status == 'CONFLICT'


def test_zero_and_one_day_routes_require_no_invented_leg(plan):
    plan['requirements'].update(days=1, departure_at='2026-11-02T18:00:00+08:00')
    plan['days'] = plan['days'][:1]
    plan['days'][0]['stops'] = plan['days'][0]['stops'][:1]
    plan['days'][0]['route_legs'] = []
    assert 'ROUTE_UNKNOWN' not in codes(check(plan))
    plan['days'] = []
    with pytest.raises(InvalidRequest): check(plan)


def test_collect_nonadjacent_overlap_and_multiple_errors(plan):
    day = plan['days'][0]
    first = day['stops'][0]
    first['end_at'] = '2026-11-02T17:00:00+08:00'
    third = copy.deepcopy(day['stops'][1]); third.update(stop_id=str(UUID(int=8000)), start_at='2026-11-02T15:00:00+08:00', end_at='2026-11-02T16:00:00+08:00')
    day['stops'].append(third)
    plan['requirements']['budget']['amount_minor'] = 1
    report = check(plan)
    assert {'TIME_OVERLAP','BUDGET_EXCEEDED','ROUTE_UNKNOWN','DUPLICATE_PLACE'} <= codes(report)
    assert any('/days/0/stops/2/start_at' in x.paths for x in report.issues if x.rule_code == 'TIME_OVERLAP')


def test_maximum_shape_preserves_all_problem_locations(plan):
    for i, day in enumerate(plan['days']):
        source = copy.deepcopy(day['stops'][0])
        day['stops'] = []
        day['route_legs'] = []
        for j in range(12):
            stop = copy.deepcopy(source); stop['stop_id'] = str(UUID(int=1000+i*12+j))
            stop['costs'] = [copy.deepcopy(stop['costs'][0]) for _ in range(10)]
            day['stops'].append(stop)
    report = check(plan)
    assert len(report.issues) <= 200 and len(report.unverified_items) <= 100
    paths = {path for x in report.issues if x.rule_code == 'COST_UNVERIFIED' for path in x.paths}
    assert len(paths) == 360 and '/days/2/stops/11/costs/9' in paths


def test_axes_and_fixture_never_verified(plan):
    plan['requirements']['budget']['included_categories'] = ['lodging']
    assert check(plan, facts_for(plan)).structure_status == 'PASS'
    assert check(plan, facts_for(plan)).fact_status == 'PARTIAL'
    for day in plan['days']:
        for s in day['stops']: s['place_ref']['provider'] = 'amap'
    plan['data_origin'] = 'REAL'
    facts = facts_for(plan, origin='REAL')
    report = check(plan, facts)
    assert report.fact_status == 'VERIFIED' and report.structure_status == 'PASS'
    facts['openings'][0]['status'] = 'CLOSED'
    assert check(plan, facts).structure_status == 'PASS' and check(plan, facts).fact_status == 'CONFLICT'
    for day in plan['days']:
        day['route_legs'] = []
    assert check(plan).fact_status == 'UNKNOWN'


def test_facts_order_and_ids_deterministic(plan):
    facts = facts_for(plan); before = copy.deepcopy(facts)
    one, two = check(plan, facts), check(plan, facts)
    assert one == two and facts == before
    ids = lambda name: UUID(int=123)
    assert check(plan, facts, id_factory=ids).report_id == UUID(int=123)
    assert [(x.axis,x.severity,x.rule_code,x.paths) for x in one.issues] == [(x.axis,x.severity,x.rule_code,x.paths) for x in two.issues]


def test_fact_record_order_does_not_change_rule_results(plan):
    facts = facts_for(plan)
    before = check(plan, facts)
    for values in facts.values(): values.reverse()
    after = check(plan, facts)
    assert before.issues == after.issues and before.cost_summary == after.cost_summary


def test_round_limit_after_real_change(plan):
    plan['days'][0]['stops'][1].update(start_at='2026-11-02T10:30:00+08:00', end_at='2026-11-02T11:30:00+08:00')
    plan['days'][2]['stops'][1]['end_at'] = '2026-11-04T19:00:00+08:00'
    facts = facts_for(plan)
    first = repair(plan, facts, NOW, max_rounds=1)
    second = repair(plan, facts, NOW, max_rounds=2)
    assert first.stop_reason == 'ROUND_LIMIT' and len(first.rounds) == 1
    assert second.stop_reason == 'NEEDS_DECISION' and len(second.rounds) == 1
    assert first.itinerary == second.itinerary


def test_repeated_state_guard_ignores_report_metadata(plan, monkeypatch):
    # Fault injection into a repair pass proves the convergence guard, not business repair success.
    import importlib
    module = importlib.import_module('app.domain.repair')
    from app.domain.repair import Change
    def no_effect(candidate, index, changes):
        changes.append(Change(kind='SHIFT', path='/days/0/stops/0', before={}, after={}))
    monkeypatch.setattr(module, 'shift', no_effect)
    counter = iter(UUID(int=i) for i in range(1, 10000))
    result = repair(plan, {}, NOW, id_factory=lambda name: next(counter))
    assert result.stop_reason == 'REPEATED_STATE' and not result.rounds


def test_shift_success_full_recheck_purity_and_idempotence(plan):
    plan['days'][0]['stops'][1].update(start_at='2026-11-02T10:30:00+08:00', end_at='2026-11-02T11:30:00+08:00')
    plan['days'][2]['stops'][1]['end_at'] = '2026-11-04T19:00:00+08:00'
    facts, original = facts_for(plan), copy.deepcopy(plan)
    result = repair(plan, facts, NOW)
    stop = result.itinerary.days[0].stops[1]
    assert stop.start_at.isoformat() == '2026-11-02T11:20:00+08:00'
    assert stop.end_at.isoformat() == '2026-11-02T12:20:00+08:00'
    assert 'TIME_OVERLAP' in codes(result.before_report) and 'TIME_OVERLAP' not in codes(result.after_report)
    assert 'OUTSIDE_TRAVEL_WINDOW' in codes(result.after_report)  # Rechecked untouched third day.
    assert result.itinerary.cost_summary == result.after_report.cost_summary
    assert plan == original and len(result.rounds) == 1 and result.stop_reason == 'NEEDS_DECISION'
    again = repair(result.itinerary, facts, NOW)
    assert not again.rounds and again.itinerary == result.itinerary
    assert result.after_report.fact_status != 'VERIFIED'


@pytest.mark.parametrize('boundary', ['opening','departure','unknown_route','no_opening','midnight'])
def test_shift_refuses_unproven_boundary(plan, boundary):
    second = plan['days'][0]['stops'][1]
    second.update(start_at='2026-11-02T10:30:00+08:00', end_at='2026-11-02T11:30:00+08:00')
    facts = facts_for(plan)
    if boundary == 'opening': facts['openings'][1]['windows'][0]['end_at'] = '2026-11-02T12:00:00+08:00'
    elif boundary == 'departure':
        plan['requirements'].update(days=1, departure_at='2026-11-02T12:00:00+08:00'); plan['days'] = plan['days'][:1]
    elif boundary == 'unknown_route': facts['routes'] = []
    elif boundary == 'no_opening': facts['openings'] = []
    elif boundary == 'midnight':
        plan['days'][0]['stops'][0].update(start_at='2026-11-02T22:30:00+08:00', end_at='2026-11-02T23:30:00+08:00')
        second.update(start_at='2026-11-02T23:00:00+08:00', end_at='2026-11-03T00:00:00+08:00')
    before = copy.deepcopy(plan)
    result = repair(plan, facts, NOW)
    assert not result.rounds and result.stop_reason == 'NEEDS_DECISION'
    assert plan == before


def test_same_day_duplicate_reconnect_unknown(plan):
    day = plan['days'][0]
    a, b = day['stops']; a['costs'] = []
    duplicate = copy.deepcopy(a); duplicate.update(stop_id=str(UUID(int=999)), start_at='2026-11-02T11:10:00+08:00', end_at='2026-11-02T11:20:00+08:00')
    day['stops'].insert(1, duplicate)
    first = copy.deepcopy(day['route_legs'][0]); first.update(to_stop_id=duplicate['stop_id'], costs=[])
    second = copy.deepcopy(first); second.update(leg_id=str(UUID(int=998)), from_stop_id=duplicate['stop_id'], to_stop_id=b['stop_id'])
    day['route_legs'] = [first, second]
    result = repair(plan, {}, NOW)
    assert len(result.itinerary.days[0].stops) == 2
    leg = result.itinerary.days[0].route_legs[0]
    assert leg.status == 'UNKNOWN' and leg.duration_minutes is None and leg.distance_meters is None
    assert leg.costs[0].amount_minor is None
    assert 'ROUTE_UNKNOWN' in codes(result.after_report) and 'DUPLICATE_PLACE' not in codes(result.after_report)
    assert 'MUST_VISIT_MISSING' not in codes(result.after_report)
    assert result.itinerary.cost_summary == result.after_report.cost_summary
    assert not repair(result.itinerary, {}, NOW).rounds


@pytest.mark.parametrize('distinct', ['cross_day','cost','label','reference'])
def test_do_not_delete_independent_content(plan, distinct):
    first = plan['days'][0]['stops'][0]
    first['costs'] = []
    target = plan['days'][1 if distinct == 'cross_day' else 0]['stops'][1]
    target.update(place_ref=copy.deepcopy(first['place_ref']), label=first['label'], environment=first['environment'], evidence_ids=copy.deepcopy(first['evidence_ids']), recommendation_evidence_ids=copy.deepcopy(first['recommendation_evidence_ids']), costs=[])
    if distinct == 'cost': target['costs'] = copy.deepcopy(EXAMPLES['itinerary']['days'][0]['stops'][0]['costs'])
    elif distinct == 'label': target['label'] += ' independent content'
    elif distinct == 'reference': target['evidence_ids'] = []
    result = repair(plan, {}, NOW)
    assert 'DUPLICATE_PLACE' in codes(result.after_report)
    assert sum(len(d.stops) for d in result.itinerary.days) == 6


@pytest.mark.parametrize('limit', [0,1,2])
def test_round_budget_and_no_progress(plan, limit):
    result = repair(plan, {}, NOW, max_rounds=limit, id_factory=lambda name: UUID(int=17))
    assert len(result.rounds) <= limit
    assert result.stop_reason == ('ROUND_LIMIT' if limit == 0 else 'NO_CHANGE')
    assert 'BUDGET_INCOMPLETE' in codes(result.after_report)


@pytest.mark.parametrize('limit', [True,-1,3,1.0])
def test_reject_invalid_repair_limit(plan, limit):
    with pytest.raises(InvalidRequest): repair(plan, {}, NOW, max_rounds=limit)


def test_offline_import_and_execution_without_configuration(tmp_path):
    script = '''
import sys, pathlib, socket, builtins, json
payload=json.loads(sys.stdin.read())
original=pathlib.Path.open
def guarded(self,*a,**k):
    if self.name.startswith('.env'): raise AssertionError('env read')
    return original(self,*a,**k)
pathlib.Path.open=guarded
real_open=builtins.open
def guarded_open(file,*a,**k):
    if isinstance(file,(str,bytes)) and pathlib.Path(file).name.startswith('.env'): raise AssertionError('env read')
    return real_open(file,*a,**k)
builtins.open=guarded_open
def blocked(*a,**k): raise AssertionError('network/connection attempted')
socket.socket=blocked
socket.create_connection=blocked
from app.domain.verify import verify
from app.domain.repair import repair
r=verify(payload, {}, '2026-10-29T02:00:00Z')
assert r.cost_summary.estimated_minor==39000
assert repair(payload, {}, '2026-10-29T02:00:00Z').after_report==r
assert not any(n.startswith(('fastapi','sqlalchemy','redis','app.config','app.health','app.business','app.persistence')) for n in sys.modules)
print('offline PASS')
'''
    env = {k:v for k,v in os.environ.items() if not any(x in k for x in ('DATABASE','REDIS','TM_ENV','CURSOR','POSTGRES'))}
    env.update(PYTHONPATH=str(ROOT/'backend'), PYTHONUTF8='1')
    result = subprocess.run([sys.executable, '-c', script], cwd=tmp_path, env=env, input=json.dumps(EXAMPLES['itinerary']), text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'offline PASS'
