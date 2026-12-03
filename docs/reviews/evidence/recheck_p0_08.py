"""Independent P0-08 regression probes using a disposable database and loopback providers."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'backend'))

from tests.persistence_support import isolated_database
from tests.test_planning import api, auth, poll, submit
from tests.test_modifications import confirm, create_base, create_proposal, indoor_model, modify_body


def unsupported_indoor(engine):
    with api(engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip, _ = create_base(client, headers)
        label = '没有匹配地点的室内候选'
        fixture.missing.add(label)
        indoor_model(fixture, label=label)
        run = poll(client, headers, submit(client, headers, tid, modify_body(trip))['run_id'])
        if run['status'] != 'SUCCEEDED':
            return {'pass': True, 'run_status': run['status'], 'error': run['error']}
        proposal = client.get(f"/api/proposals/{run['result']['proposal_id']}", headers=headers).json()
        stop = proposal['itinerary']['days'][1]['stops'][0]
        response = confirm(client, headers, proposal)
        return {'pass': stop['environment'] != 'INDOOR', 'place_ref': stop['place_ref'],
                'evidence_ids': stop['evidence_ids'], 'recommendation_ids': stop['recommendation_evidence_ids'],
                'proposal_environment': stop['environment'], 'confirm_http': response.status_code}


def untouched_taxi(engine):
    with api(engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        original = fixture.day

        def mixed_modes(index):
            value = original(index)
            if index == 1:
                value['connections'][0]['mode'] = 'taxi'
            return value

        fixture.day = mixed_modes
        tid, trip, base = create_base(client, headers)
        indoor_model(fixture)
        proposal = create_proposal(client, headers, tid, trip)
        assert confirm(client, headers, proposal).status_code == 200
        second = client.get(f'/api/trips/{trip}/revisions/2', headers=headers).json()

        def taxi_warnings(revision):
            return [x for x in revision['verification_report']['unverified_items'] if '出租车' in x or 'taxi' in x.lower()]

        assert taxi_warnings(base)
        same_day = base['itinerary']['days'][0] == second['itinerary']['days'][0]
        return {'pass': same_day and bool(taxi_warnings(second)), 'first_day_unchanged': same_day,
                'base_warnings': taxi_warnings(base), 'proposal_warnings': taxi_warnings(proposal),
                'revision_2_warnings': taxi_warnings(second)}


def time_only(engine):
    with api(engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip, base = create_base(client, headers)
        def time_edit(data):
            stop = data['required']['stops'][0]
            fields = {k: stop[k] for k in ('stop_id','kind','label','end_at','environment')}
            return {'questions': [], 'replacements': [{**fields, 'start_at': '2026-11-03T09:50:00+08:00', 'costs': []}]}
        fixture.model_override['modify_day'] = time_edit
        request = {**modify_body(trip), 'text': '仅将第二天第一个活动开始时间提前十分钟。地点、结束时间和费用都保持原样。'}
        run = poll(client, headers, submit(client, headers, tid, request)['run_id'])
        if run['status'] != 'SUCCEEDED':
            return {'pass': False, 'status': run['status'], 'error': run['error']}
        proposal = client.get(f"/api/proposals/{run['result']['proposal_id']}", headers=headers).json()
        def amounts(plan):
            return [item['amount_minor'] for item in plan['days'][1]['stops'][0]['costs']]
        before, after = amounts(base['itinerary']), amounts(proposal['itinerary'])
        confirmed = confirm(client, headers, proposal)
        return {'pass': before == after and confirmed.status_code == 200,
                'before_stop_amounts': before, 'after_stop_amounts': after,
                'confirm_http': confirmed.status_code, 'estimated_delta': proposal['diff_json']['estimated_delta']}


if __name__ == '__main__':
    with isolated_database() as engine:
        result = {probe.__name__: probe(engine) for probe in (unsupported_indoor, untouched_taxi, time_only)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(int(not all(row['pass'] for row in result.values())))
