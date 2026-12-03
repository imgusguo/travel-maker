"""Verify how unchanged and explicitly revised stop estimates reach version 2."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'backend'))

from tests.persistence_support import isolated_database
from tests.test_modifications import api, auth, confirm, create_base, modify_body, poll, submit


def check(engine, shift, requested_price):
    with api(engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip, base = create_base(client, headers)
        old_day = base['itinerary']['days'][1]
        old_stop = old_day['stops'][0]
        old_amount = old_stop['costs'][0]['amount_minor']
        assert old_amount == 5000

        def edit(data):
            stop = data['required']['stops'][0]
            replacement = {k: stop[k] for k in ('stop_id', 'kind', 'label', 'start_at', 'end_at', 'environment')}
            if shift:
                replacement['start_at'] = '2026-11-03T09:50:00+08:00'
            replacement['costs'] = ([] if requested_price is None else
                                    [{'category': 'attractions', 'amount_minor': requested_price}])
            return {'replacements': [replacement], 'questions': []}

        fixture.model_override['modify_day'] = edit
        request = modify_body(trip)
        request['text'] = '第二天第一项活动地点不变。' + ('开始时间提前十分钟。' if shift else '时间不变。') + (
            '保留原有费用。' if requested_price is None else '门票按每人30元估算，其余费用不变。')
        status = poll(client, headers, submit(client, headers, tid, request)['run_id'])
        record = {'shift_start': shift, 'requested_minor': requested_price, 'old_minor': old_amount,
                  'status': status['status'], 'error': (status['error'] or {}).get('error', {}).get('code')}
        if status['status'] != 'SUCCEEDED':
            return {**record, 'pass': False}
        proposal = client.get(f"/api/proposals/{status['result']['proposal_id']}", headers=headers).json()
        count = len(fixture.stub.requests)
        confirmation = confirm(client, headers, proposal)
        if confirmation.status_code != 200:
            return {**record, 'confirm_http': confirmation.status_code, 'pass': False}
        saved = client.get(f'/api/trips/{trip}/revisions/2', headers=headers).json()
        day = saved['itinerary']['days'][1]
        stop = day['stops'][0]
        amount = stop['costs'][0]['amount_minor']
        expected = old_amount if requested_price is None else requested_price
        return {**record, 'revision': saved['revision'], 'saved_minor': amount,
                'start_minute': stop['start_at'][11:16], 'pass': (
                    stop['start_at'][11:16] == ('09:50' if shift else '10:00') and amount == expected
                    and day['route_legs'] == old_day['route_legs'] and len(fixture.stub.requests) == count)}


if __name__ == '__main__':
    with isolated_database() as engine:
        results = [check(engine, shift, price) for shift, price in [(True, None), (False, 3000), (True, 3000)]]
    print(json.dumps(results, ensure_ascii=False, indent=2))
    sys.exit(int(not all(result['pass'] for result in results)))
