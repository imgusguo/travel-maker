"""Independent, explicit FIXTURE inputs/expectations for R01/R02 regressions."""
import copy
import json
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[3]
NOW = '2026-10-29T02:00:00Z'


def base():
    data = json.loads((ROOT/'contracts/fixtures/p0-cases.json').read_text(encoding='utf-8'))
    plan = copy.deepcopy(next(x['value'] for x in data['examples'] if x['id'] == 'itinerary'))
    facts = {'evidence': [], 'openings': [], 'routes': []}
    def source(places, day):
        key = str(UUID(int=10000+len(facts['evidence'])))
        facts['evidence'].append(dict(evidence_id=key, source='fixture:independent-review', places=copy.deepcopy(places),
            date=day, collected_at='2026-10-28T00:00:00Z', expires_at='2026-11-05T00:00:00Z', status='HIT', data_origin='FIXTURE'))
        return [key]
    for day in plan['days']:
        for stop in day['stops']:
            facts['openings'].append(dict(place_ref=copy.deepcopy(stop['place_ref']), date=day['date'], status='OPEN',
                windows=[dict(start_at=day['date']+'T09:00:00+08:00', end_at=day['date']+'T18:00:00+08:00')],
                evidence_ids=source([stop['place_ref']],day['date'])))
        for first, second, leg in zip(day['stops'],day['stops'][1:],day['route_legs']):
            facts['routes'].append(dict(from_place=copy.deepcopy(first['place_ref']),to_place=copy.deepcopy(second['place_ref']),
                date=day['date'],mode=leg['mode'],duration_minutes=leg['duration_minutes'],status='KNOWN',
                evidence_ids=source([first['place_ref'],second['place_ref']],day['date'])))
    return plan, facts


def second_source(facts, kind, position, **changes):
    row = copy.deepcopy(facts[kind][position])
    evidence = copy.deepcopy(next(e for e in facts['evidence'] if e['evidence_id'] == row['evidence_ids'][0]))
    evidence['evidence_id'] = str(UUID(int=30000+len(facts['evidence'])))
    evidence['source'] = 'fixture:independent-secondary'
    facts['evidence'].append(evidence)
    row['evidence_ids'] = [evidence['evidence_id']]
    row.update(changes)
    facts[kind].append(row)
    return row


def damage(facts, row, reason):
    evidence = next(e for e in facts['evidence'] if e['evidence_id'] == row['evidence_ids'][0])
    if reason == 'expired': evidence['expires_at'] = NOW
    elif reason == 'wrong_object': evidence['places'] = [dict(provider='fixture',place_id='different')]
    elif reason == 'wrong_date': row['date'] = '2026-11-01'
    elif reason == 'missing_source': evidence.pop('source')
    elif reason == 'missing_time': evidence.pop('collected_at')
    else: raise AssertionError(reason)


ROUTE_CASES = [
    'known_plus_unknown_null', 'known_plus_unknown_residual',
    'leg_unknown_residual', 'leg_not_checked_residual',
    'only_unknown_null', 'only_unknown_residual', 'known_missing_duration',
    'consistent_known', 'contradictory_known', 'explicit_conflict',
    'explicit_leg_conflict', 'verified_leg_contradicts_known',
    *['invalid_second_'+x for x in ('expired','wrong_object','wrong_date','missing_source','missing_time')],
]


def route_case(name):
    plan, facts = base()
    conflict = name in ('contradictory_known','explicit_conflict','explicit_leg_conflict','verified_leg_contradicts_known')
    if name == 'known_plus_unknown_null': second_source(facts,'routes',0,status='UNKNOWN',duration_minutes=None)
    elif name == 'known_plus_unknown_residual': second_source(facts,'routes',0,status='UNKNOWN',duration_minutes=99)
    elif name in ('leg_unknown_residual','leg_not_checked_residual'):
        plan['days'][0]['route_legs'][0].update(status='UNKNOWN' if name.startswith('leg_unknown') else 'NOT_CHECKED',duration_minutes=1)
    elif name.startswith('only_unknown'): facts['routes'][0].update(status='UNKNOWN',duration_minutes=None if name.endswith('null') else 99)
    elif name == 'known_missing_duration': facts['routes'][0].pop('duration_minutes')
    elif name == 'consistent_known': second_source(facts,'routes',0)
    elif name == 'contradictory_known': second_source(facts,'routes',0,duration_minutes=99)
    elif name == 'explicit_conflict': second_source(facts,'routes',0,status='CONFLICT',duration_minutes=None)
    elif name == 'explicit_leg_conflict': plan['days'][0]['route_legs'][0]['status']='CONFLICT'
    elif name == 'verified_leg_contradicts_known': plan['days'][0]['route_legs'][0]['duration_minutes']=1
    elif name.startswith('invalid_second_'):
        row=second_source(facts,'routes',0,duration_minutes=99); damage(facts,row,name.removeprefix('invalid_second_'))
    else: raise AssertionError(name)
    return plan, facts, {'route_conflict':conflict}


REPAIR_POSITIVE = ['known_only','open_plus_unknown','open_plus_empty_open','route_plus_unknown_null',
                   'route_plus_unknown_residual','all_consistent','all_with_unknown']
REPAIR_NEGATIVE = [
    'only_unknown_opening','only_empty_open','only_unknown_route','only_unknown_residual_route','route_missing_duration',
    'closed','opening_conflict','contradictory_openings','route_conflict','contradictory_routes',
    'opening_boundary','departure_boundary','day_boundary',
    *[kind+'_'+x for kind in ('opening','route') for x in ('expired','wrong_object','wrong_date','missing_source','missing_time')],
]


def repair_case(name):
    plan, facts = base()
    plan['days'][0]['stops'][1].update(start_at='2026-11-02T10:30:00+08:00',end_at='2026-11-02T11:30:00+08:00')
    # A risk on an untouched date must survive every repair attempt.
    plan['days'][2]['stops'][1]['end_at']='2026-11-04T19:00:00+08:00'
    if name in ('open_plus_unknown','all_with_unknown'): second_source(facts,'openings',1,status='UNKNOWN',windows=[])
    if name == 'open_plus_empty_open': second_source(facts,'openings',1,windows=[])
    if name in ('route_plus_unknown_null','all_with_unknown'): second_source(facts,'routes',0,status='UNKNOWN',duration_minutes=None)
    if name == 'route_plus_unknown_residual': second_source(facts,'routes',0,status='UNKNOWN',duration_minutes=99)
    if name == 'all_consistent':
        second_source(facts,'openings',1); second_source(facts,'routes',0)
    if name == 'only_unknown_opening': facts['openings'][1].update(status='UNKNOWN',windows=[])
    elif name == 'only_empty_open': facts['openings'][1]['windows']=[]
    elif name == 'only_unknown_route': facts['routes'][0].update(status='UNKNOWN',duration_minutes=None)
    elif name == 'only_unknown_residual_route': facts['routes'][0].update(status='UNKNOWN',duration_minutes=99)
    elif name == 'route_missing_duration': facts['routes'][0].pop('duration_minutes')
    elif name == 'closed': facts['openings'][1]['status']='CLOSED'
    elif name == 'opening_conflict': second_source(facts,'openings',1,status='CONFLICT',windows=[])
    elif name == 'contradictory_openings': second_source(facts,'openings',1,status='CLOSED',windows=[])
    elif name == 'route_conflict': second_source(facts,'routes',0,status='CONFLICT',duration_minutes=None)
    elif name == 'contradictory_routes': second_source(facts,'routes',0,duration_minutes=99)
    elif name == 'opening_boundary': facts['openings'][1]['windows'][0]['end_at']='2026-11-02T12:00:00+08:00'
    elif name == 'departure_boundary':
        plan['requirements'].update(days=1,departure_at='2026-11-02T12:00:00+08:00'); plan['days']=plan['days'][:1]
    elif name == 'day_boundary':
        plan['days'][0]['stops'][0].update(start_at='2026-11-02T22:30:00+08:00',end_at='2026-11-02T23:30:00+08:00')
        plan['days'][0]['stops'][1].update(start_at='2026-11-02T23:00:00+08:00',end_at='2026-11-03T00:00:00+08:00')
        for row in facts['openings'][:2]:
            row['windows']=[dict(start_at='2026-11-02T00:00:00+08:00',end_at='2026-11-03T00:00:00+08:00')]
    else:
        for kind in ('opening','route'):
            if name.startswith(kind+'_') and name not in REPAIR_POSITIVE:
                row=facts['openings'][1] if kind=='opening' else facts['routes'][0]
                damage(facts,row,name.removeprefix(kind+'_'))
    return plan, facts, {'can_shift':name in REPAIR_POSITIVE,'third_day_risk':name!='departure_boundary'}
