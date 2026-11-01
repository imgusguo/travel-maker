"""Independent P0-05 behavioral probes. Pure FIXTURE data, no I/O in engine."""
import copy
import json
import sys
from pathlib import Path
from uuid import UUID
ROOT = next(p for p in Path(__file__).resolve().parents if (p/'contracts/fixtures/p0-cases.json').is_file())
sys.path.insert(0, str(ROOT/'backend'))
from app.domain.verify import verify
from app.domain.repair import repair
EXAMPLES={x['id']:x['value'] for x in json.loads((ROOT/'contracts/fixtures/p0-cases.json').read_text(encoding='utf-8'))['examples'] if x['valid']}
NOW='2026-10-29T02:00:00Z'

def facts_for(plan):
    """Build explicit, independent normalized FIXTURE observations."""
    facts={'evidence':[],'openings':[],'routes':[]}
    def source(places,day):
        key=str(UUID(int=10000+len(facts['evidence'])))
        facts['evidence'].append(dict(evidence_id=key,source='fixture:independent-review',places=copy.deepcopy(places),
            date=day,collected_at='2026-10-28T00:00:00Z',expires_at='2026-11-05T00:00:00Z',status='HIT',data_origin='FIXTURE'))
        return [key]
    for day in plan['days']:
        for stop in day['stops']:
            facts['openings'].append(dict(place_ref=copy.deepcopy(stop['place_ref']),date=day['date'],status='OPEN',
                windows=[dict(start_at=day['date']+'T09:00:00+08:00',end_at=day['date']+'T18:00:00+08:00')],
                evidence_ids=source([stop['place_ref']],day['date'])))
        for first,second,leg in zip(day['stops'],day['stops'][1:],day['route_legs']):
            facts['routes'].append(dict(from_place=copy.deepcopy(first['place_ref']),to_place=copy.deepcopy(second['place_ref']),
                date=day['date'],mode=leg['mode'],duration_minutes=leg['duration_minutes'],status='KNOWN',
                evidence_ids=source([first['place_ref'],second['place_ref']],day['date'])))
    return facts

results = {}
def status(report):
    return {'structure':report.structure_status, 'fact':report.fact_status,
            'route_conflicts':[x.model_dump(mode='json') for x in report.issues if x.rule_code=='ROUTE_CONFLICT']}

plan = copy.deepcopy(EXAMPLES['itinerary'])
facts = facts_for(plan)
baseline = verify(plan, facts, NOW)
unknown = copy.deepcopy(facts['routes'][0])
unknown.update(status='UNKNOWN', duration_minutes=None)
evidence=copy.deepcopy(facts['evidence'][2])
evidence.update(evidence_id=str(UUID(int=30000)),source='fixture:secondary-route-with-no-result')
facts['evidence'].append(evidence)
unknown['evidence_ids']=[evidence['evidence_id']]
facts['routes'].append(unknown)
mixed = verify(plan, facts, NOW)
results['unknown_route_mixed_with_known']={'baseline':status(baseline),'mixed':status(mixed)}

shift_plan = copy.deepcopy(EXAMPLES['itinerary'])
shift_plan['days'][0]['stops'][1].update(start_at='2026-11-02T10:30:00+08:00',end_at='2026-11-02T11:30:00+08:00')
shift_facts = facts_for(shift_plan)
def shifted(result):
    stop=result.itinerary.days[0].stops[1]
    return {'start_at':stop.start_at.isoformat(),'end_at':stop.end_at.isoformat(),
            'rounds':len(result.rounds),'stop_reason':result.stop_reason,
            'codes':sorted({x.rule_code for x in result.after_report.issues})}
results['repair_with_unknown_opening']={'known_only':shifted(repair(shift_plan,shift_facts,NOW))}
unknown_opening=copy.deepcopy(shift_facts['openings'][1])
unknown_opening.update(status='UNKNOWN',windows=[])
evidence=copy.deepcopy(shift_facts['evidence'][1])
evidence.update(evidence_id=str(UUID(int=30001)),source='fixture:secondary-opening-with-no-result')
shift_facts['evidence'].append(evidence)
unknown_opening['evidence_ids']=[evidence['evidence_id']]
shift_facts['openings'].append(unknown_opening)
results['repair_with_unknown_opening']['known_plus_unknown']=shifted(repair(shift_plan,shift_facts,NOW))

# A bare UNKNOWN planning label with a stale number is not an explicit claim.
plan2=copy.deepcopy(EXAMPLES['itinerary'])
facts2=facts_for(plan2)
plan2['days'][0]['route_legs'][0].update(status='UNKNOWN',duration_minutes=1)
results['unknown_planning_duration_against_known_fact']=status(verify(plan2,facts2,NOW))

control=copy.deepcopy(facts)
control['routes'][-1].update(status='KNOWN',duration_minutes=99)
results['different_known_route_control']=status(verify(plan,control,NOW))
control=copy.deepcopy(shift_facts)
control['openings'][-1]['status']='CLOSED'
results['closed_opening_control']={'verify':status(verify(shift_plan,control,NOW)),
                                  'repair':shifted(repair(shift_plan,control,NOW))}

results['findings_reproduced']={
    'P0-05-R01': baseline.fact_status!='CONFLICT' and mixed.fact_status=='CONFLICT',
    'P0-05-R02': results['repair_with_unknown_opening']['known_only']['rounds']==1
        and results['repair_with_unknown_opening']['known_plus_unknown']['rounds']==0,
}
assert all(results['findings_reproduced'].values()), 'Original finding no longer reproduces; inspect updated behavior'

path=ROOT/'.local/review-p0-05-probes.json'
path.write_text(json.dumps(results,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print(json.dumps(results,ensure_ascii=False,indent=2))
