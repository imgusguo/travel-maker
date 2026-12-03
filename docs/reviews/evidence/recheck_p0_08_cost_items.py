"""Check that a local fee edit preserves another line item in the same category."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'backend'))

from tests.persistence_support import isolated_database
from tests.test_modifications import api, auth, confirm, create_base, modify_body, poll, submit


def check(engine):
    with api(engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        original = fixture.day

        def two_attraction_fees(index):
            day = original(index)
            if index == 2:
                day['stops'][0]['costs'].append({'category': 'attractions', 'amount_minor': 2000})
            return day

        fixture.day = two_attraction_fees
        tid, trip, base = create_base(client, headers)

        def edit(data):
            stop = data['required']['stops'][0]
            fields = {k: stop[k] for k in ('stop_id', 'label', 'kind', 'environment', 'start_at', 'end_at')}
            return {'questions': [], 'replacements': [
                {**fields, 'costs': [{'category': 'attractions', 'amount_minor': 3000}]}
            ]}

        fixture.model_override['modify_day'] = edit
        body = {**modify_body(trip), 'text': '第二天第一站有两笔景点费用。仅把第一笔50元改为每人30元估算，第二笔20元及其他内容保持。'}
        result = poll(client, headers, submit(client, headers, tid, body)['run_id'])
        if result['status'] != 'SUCCEEDED':
            code = (result['error'] or {}).get('error', {}).get('code')
            return {'pass': code == 'CLARIFICATION_REQUIRED', 'error': code}
        proposal = client.get(f"/api/proposals/{result['result']['proposal_id']}", headers=headers).json()
        assert confirm(client, headers, proposal).status_code == 200
        saved = client.get(f'/api/trips/{trip}/revisions/2', headers=headers).json()

        def amounts(revision):
            return [item['amount_minor'] for item in revision['itinerary']['days'][1]['stops'][0]['costs']]
        assert amounts(base) == [5000, 2000]
        return {'before': amounts(base), 'after': amounts(saved), 'diff': proposal['diff_json']['estimated_delta'],
                'pass': amounts(saved) == [3000, 2000]}


if __name__ == '__main__':
    with isolated_database() as engine:
        observed = check(engine)
    print(json.dumps(observed, ensure_ascii=False, indent=2))
    sys.exit(int(not observed['pass']))
