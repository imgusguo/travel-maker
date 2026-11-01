"""R01/R02 before/after FIXTURE witness; expected behavior is hand specified."""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from app.domain.verify import verify
from app.domain.repair import repair
from tests.domain.fix_cases import NOW, ROUTE_CASES, REPAIR_POSITIVE, REPAIR_NEGATIVE, route_case, repair_case


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def report_view(report):
    return dict(structure_status=report.structure_status,fact_status=report.fact_status,
        codes=sorted({x.rule_code for x in report.issues}),
        issues=[x.model_dump(mode='json') for x in report.issues],cost_summary=report.cost_summary.model_dump())


def observe(plan,facts,kind):
    report=verify(plan,facts,NOW)
    result={'report':report_view(report)}
    if kind=='R02':
        repaired=repair(plan,facts,NOW)
        stop=repaired.itinerary.days[0].stops[1]
        result.update(start_at=stop.start_at.isoformat(),end_at=stop.end_at.isoformat(),
            rounds=len(repaired.rounds),stop_reason=repaired.stop_reason,
            after_report=report_view(repaired.after_report),
            changes=[x.model_dump(mode='json')['changes'] for x in repaired.rounds],
            summary_consistent=repaired.itinerary.cost_summary==repaired.after_report.cost_summary)
    return result


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--phase',choices=['before','after'],required=True)
    parser.add_argument('--evidence',type=Path,required=True)
    args=parser.parse_args()
    rows=[]
    for kind,names,factory in [('R01',ROUTE_CASES,route_case),('R02',REPAIR_POSITIVE+REPAIR_NEGATIVE,repair_case)]:
        for name in names:
            plan,facts,expected=factory(name)
            original=copy.deepcopy((plan,facts))
            actual=observe(plan,facts,kind)
            ordered={k:list(reversed(v)) for k,v in facts.items()}
            reordered=observe(plan,ordered,kind)
            if kind=='R01':
                correct=('ROUTE_CONFLICT' in actual['report']['codes'])==expected['route_conflict']
                correct &= (actual['report']['fact_status']=='CONFLICT')==expected['route_conflict']
            else:
                target= ('2026-11-02T11:20:00+08:00','2026-11-02T12:20:00+08:00') if expected['can_shift'] else (plan['days'][0]['stops'][1]['start_at'],plan['days'][0]['stops'][1]['end_at'])
                correct=(actual['start_at'],actual['end_at'])==target
                correct &= actual['rounds']==(1 if expected['can_shift'] else 0)
                correct &= actual['summary_consistent'] and actual['rounds']<=2
                if expected['third_day_risk']:
                    correct &= any(x['rule_code']=='OUTSIDE_TRAVEL_WINDOW' and '/days/2/stops/1/end_at' in x['paths'] for x in actual['after_report']['issues'])
            untouched=(plan,facts)==original and ordered=={k:list(reversed(v)) for k,v in original[1].items()}
            order_invariant=actual==reordered
            correct=bool(correct and untouched and order_invariant and actual['report']['fact_status']!='VERIFIED')
            rows.append(dict(finding=kind,case=name,input_sha256=digest(original),expected=expected,actual=actual,
                input_unchanged=untouched,order_invariant=order_invariant,correct_behavior=correct))
    result={'phase':args.phase,'scope':'Pure FIXTURE algorithm; no provider/API acceptance',
        'correct_cases':sum(x['correct_behavior'] for x in rows),'total_cases':len(rows),'cases':rows,
        'source_hashes':{str(p.relative_to(ROOT)).replace('\\','/'):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((ROOT/'backend/app/domain').glob('*.py'))}}
    result['result']='PASS' if all(x['correct_behavior'] for x in rows) else 'DEFECTS_REPRODUCED' if args.phase=='before' else 'FAIL'
    args.evidence.parent.mkdir(exist_ok=True,parents=True)
    args.evidence.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if k not in ('cases','source_hashes')}))
    return 0 if args.phase=='before' or result['result']=='PASS' else 1


if __name__=='__main__':
    raise SystemExit(main())
