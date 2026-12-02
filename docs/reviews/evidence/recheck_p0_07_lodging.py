"""Check optional place identity through public planning endpoints on loopback fixtures."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'backend'))

from tests.persistence_support import isolated_database
from tests.test_planning import api, auth, extract_with, poll, request_body, submit, thread


def check(engine, case):
    lodging = {'label': '西湖测试酒店', 'place_ref': None}
    with api(engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        body = request_body()
        body['text'] = '在杭州旅行。' if case == 'panel_only' else '在杭州旅行，住西湖测试酒店。'
        if case != 'panel_only':
            extract_with(fixture, lodging=lodging)
        if case == 'text_only':
            body['requirements'].pop('lodging', None)
        else:
            body['requirements']['lodging'] = lodging
        tid = thread(client, headers)
        run_id = submit(client, headers, tid, body)['run_id']
        result = poll(client, headers, run_id)
        saved = None
        if result['status'] == 'SUCCEEDED':
            trip = client.get(f"/api/trips/{result['result']['trip_id']}", headers=headers)
            trip.raise_for_status()
            saved = trip.json()['itinerary']['requirements']['lodging']
        messages = client.get(f'/api/threads/{tid}/messages', headers=headers).json()['items']
        return {'case': case, 'status': result['status'], 'error': (result['error'] or {}).get('error', {}).get('code'),
                'stored_reply': messages[-1]['content'], 'saved_lodging': saved, 'pass': saved == lodging}


if __name__ == '__main__':
    with isolated_database() as engine:
        results = [check(engine, case) for case in ('same', 'text_only', 'panel_only')]
    print(json.dumps(results, ensure_ascii=False, indent=2))
    sys.exit(int(not all(item['pass'] for item in results)))
