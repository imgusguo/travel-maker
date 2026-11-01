"""Correct-behavior R01/R02 regressions; expected times/claims are hand specified."""
import copy

import pytest

from app.domain.repair import repair
from app.domain.verify import verify
from tests.domain.fix_cases import NOW, ROUTE_CASES, REPAIR_POSITIVE, REPAIR_NEGATIVE, route_case, repair_case, base, second_source


def codes(report):
    return {x.rule_code for x in report.issues}


@pytest.mark.parametrize('name',ROUTE_CASES)
def test_r01_route_classification_order_and_purity(name):
    plan, facts, expected = route_case(name)
    original = copy.deepcopy((plan,facts))
    report = verify(plan,facts,NOW)
    assert ('ROUTE_CONFLICT' in codes(report)) == expected['route_conflict']
    assert (report.fact_status=='CONFLICT') == expected['route_conflict']
    # All these observations are FIXTURE, never real provider verification.
    assert report.fact_status != 'VERIFIED'
    if 'unknown' in name or name=='known_missing_duration':
        assert any(x.rule_code=='ROUTE_UNKNOWN' and '/days/0/route_legs/0' in x.paths for x in report.issues)
    assert (plan,facts)==original
    reverse={k:list(reversed(v)) for k,v in facts.items()}
    reordered=verify(plan,reverse,NOW)
    assert report.issues==reordered.issues
    assert report.cost_summary==reordered.cost_summary and report.fact_status==reordered.fact_status
    assert reverse=={k:list(reversed(v)) for k,v in original[1].items()}


@pytest.mark.parametrize('name',REPAIR_POSITIVE+REPAIR_NEGATIVE)
def test_r02_safe_repair_order_and_purity(name):
    plan, facts, expected=repair_case(name)
    original=copy.deepcopy((plan,facts))
    result=repair(plan,facts,NOW)
    stop=result.itinerary.days[0].stops[1]
    if expected['can_shift']:
        assert stop.start_at.isoformat()=='2026-11-02T11:20:00+08:00'
        assert stop.end_at.isoformat()=='2026-11-02T12:20:00+08:00'
        assert len(result.rounds)==1
        assert 'TIME_OVERLAP' not in codes(result.after_report)
        assert 'ROUTE_GAP_TOO_SHORT' not in codes(result.after_report)
    else:
        assert not result.rounds
        assert stop.start_at.isoformat()==original[0]['days'][0]['stops'][1]['start_at']
        assert stop.end_at.isoformat()==original[0]['days'][0]['stops'][1]['end_at']
    assert 'TIME_OVERLAP' in codes(result.before_report)
    if expected['third_day_risk']:
        for report in (result.before_report,result.after_report):
            assert any(x.rule_code=='OUTSIDE_TRAVEL_WINDOW' and '/days/2/stops/1/end_at' in x.paths for x in report.issues)
    assert result.itinerary.cost_summary==result.after_report.cost_summary
    assert result.after_report.fact_status!='VERIFIED' and len(result.rounds)<=2
    assert (plan,facts)==original
    reverse={k:list(reversed(v)) for k,v in facts.items()}
    reordered=repair(plan,reverse,NOW)
    assert result.itinerary==reordered.itinerary
    assert result.after_report.issues==reordered.after_report.issues
    assert result.stop_reason==reordered.stop_reason
    assert reverse=={k:list(reversed(v)) for k,v in original[1].items()}


@pytest.mark.parametrize('kind',['routes','openings'])
def test_unknown_observation_keeps_gap_even_with_synthetic_real_labels(kind):
    # Label simulation only: no real provider request is performed by this test.
    plan,facts=base()
    def relabel(value):
        if isinstance(value,dict):
            if 'data_origin' in value: value['data_origin']='REAL'
            if 'provider' in value: value['provider']='amap'
            for child in value.values(): relabel(child)
        elif isinstance(value,list):
            for child in value: relabel(child)
    relabel(plan); relabel(facts)
    plan['requirements']['budget']['included_categories']=['lodging']
    assert verify(plan,facts,NOW).fact_status=='VERIFIED'
    if kind=='routes': unknown=second_source(facts,kind,0,status='UNKNOWN',duration_minutes=None)
    else: unknown=second_source(facts,kind,1,status='UNKNOWN',windows=[])
    original=copy.deepcopy((plan,facts))
    report=verify(plan,facts,NOW)
    assert report.fact_status=='PARTIAL'
    assert ('ROUTE_UNKNOWN' if kind=='routes' else 'OPENING_UNKNOWN') in codes(report)
    assert not {'ROUTE_CONFLICT','OPENING_CONFLICT'} & codes(report)
    assert unknown['status']=='UNKNOWN' and (plan,facts)==original


def test_consistent_closed_observations_reject_with_stable_all_source_refs():
    plan,facts,expected=repair_case('closed')
    second=second_source(facts,'openings',1)
    evidence=set(facts['openings'][1]['evidence_ids']+second['evidence_ids'])
    original=copy.deepcopy((plan,facts))
    result=repair(plan,facts,NOW)
    reversed_facts={k:list(reversed(v)) for k,v in facts.items()}
    reordered=repair(plan,reversed_facts,NOW)
    assert not result.rounds and not reordered.rounds
    assert result.after_report.issues==reordered.after_report.issues
    closed=[x for x in result.after_report.issues if x.rule_code=='PLACE_CLOSED']
    assert len(closed)==1 and {str(x) for x in closed[0].evidence_ids}==evidence
    assert (plan,facts)==original
