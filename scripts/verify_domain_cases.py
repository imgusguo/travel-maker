"""Execute only the nine P0-05 DOMAIN fixtures; no configuration or I/O adapters."""
import argparse
import copy
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.domain.validation import InvalidRequest, validate_requirements
from app.domain.verify import verify
from app.domain.repair import repair


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--evidence', type=Path, required=True)
    args = parser.parse_args()
    data = json.loads((ROOT/'contracts/fixtures/p0-cases.json').read_text(encoding='utf-8'))
    samples = {x['id']:x['value'] for x in data['examples'] if x['valid']}
    rows = []
    result = {'result':'FAIL', 'scope':'P0-05 pure FIXTURE algorithm only', 'cases':rows,
              'provider_calls':0, 'original_execution_status':'NOT_RUN unchanged',
              'excluded_full_business_scenarios':['P0-C09','P0-C31']}
    try:
        for case in data['scenarios']:
            if case['node'] != 'P0-05':
                continue
            sample = copy.deepcopy(samples[case['input_ref']])
            for operation in case['changes']:
                assert operation['op'] == 'replace'
                parts, node = operation['path'].strip('/').split('/'), sample
                for part in parts[:-1]:
                    node = node[int(part)] if isinstance(node, list) else node[part]
                node[int(parts[-1]) if isinstance(node,list) else parts[-1]] = copy.deepcopy(operation['value'])
            row = {'case_id':case['case_id'], 'test_node':'tests/domain/test_rules.py::test_nine_fixed_scenarios['+case['case_id']+']', 'expected':case['expected']}
            rows.append(row)
            if 'error_code' in case['expected']:
                try:
                    validate_requirements(sample)
                except InvalidRequest as exc:
                    assert exc.code == case['expected']['error_code']
                    row['actual'] = {'error_code':exc.code, 'details':exc.details}
                else:
                    raise AssertionError('Expected domain failure')
            else:
                report = verify(sample, {}, data['reference_now'])
                actual_codes = {issue.rule_code for issue in report.issues}
                assert set(case['expected']['rule_codes']) <= actual_codes
                for key in ('structure_status', 'fact_status'):
                    if key in case['expected']:
                        assert getattr(report,key) == case['expected'][key]
                row['actual'] = report.model_dump(mode='json')
            row['result'] = 'PASS'
        assert len(rows) == 9
        # Controlled repair witness: fix day one while retaining day-three risk.
        plan = copy.deepcopy(samples['itinerary'])
        a, b = plan['days'][0]['stops']
        b.update(start_at='2026-11-02T10:30:00+08:00', end_at='2026-11-02T11:30:00+08:00')
        plan['days'][2]['stops'][1]['end_at'] = '2026-11-04T19:00:00+08:00'
        original = copy.deepcopy(plan)
        key = '00000000-0000-4000-8000-000000009999'
        facts = {'evidence':[dict(evidence_id=key, source='fixture:manual-repair-witness',
            places=[a['place_ref'],b['place_ref']], date='2026-11-02', collected_at='2026-10-28T00:00:00Z',
            expires_at='2026-11-05T00:00:00Z', status='HIT', data_origin='FIXTURE')],
            'openings':[dict(place_ref=b['place_ref'], date='2026-11-02', status='OPEN',
                windows=[dict(start_at='2026-11-02T09:00:00+08:00',end_at='2026-11-02T18:00:00+08:00')],evidence_ids=[key])],
            'routes':[dict(from_place=a['place_ref'],to_place=b['place_ref'], date='2026-11-02',mode='public_transit',
                duration_minutes=20,status='KNOWN',evidence_ids=[key])]}
        repaired = repair(plan, facts, data['reference_now'])
        assert repaired.itinerary.days[0].stops[1].start_at.isoformat() == '2026-11-02T11:20:00+08:00'
        assert repaired.itinerary.days[0].stops[1].end_at.isoformat() == '2026-11-02T12:20:00+08:00'
        assert plan == original and repaired.stop_reason == 'NEEDS_DECISION'
        assert 'OUTSIDE_TRAVEL_WINDOW' in {x.rule_code for x in repaired.after_report.issues}
        assert 'TIME_OVERLAP' not in {x.rule_code for x in repaired.after_report.issues}
        assert repaired.itinerary.cost_summary.estimated_minor == 39000
        result['mechanical_repair'] = repaired.model_dump(mode='json')
        result['result'] = 'PASS'
    finally:
        args.evidence.parent.mkdir(parents=True,exist_ok=True)
        args.evidence.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({'result':result['result'],'domain_scenarios':len(rows),'provider_calls':0}))


if __name__ == '__main__':
    main()
