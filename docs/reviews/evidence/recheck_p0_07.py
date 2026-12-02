"""Run with the backend's locked Python, project test PG/Redis, and no live providers."""
from datetime import datetime
import json
import sys
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import redis
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'backend'))

from app.persistence.models import Usage
from app.persistence.repositories import UserResources
from app.planning.store import OWNER_LOCK
from tests.persistence_support import isolated_database
from tests.planning_support import Hangzhou, request_body
from tests.provider_stub import server
from tests.test_planning import api, auth, poll, rows, running_api, settings_for, submit, thread, verify_terminal


def conflict(engine):
    with api(engine) as (client, origin, stub, _):
        body = request_body()
        body['text'] = '只步行，绝对不要乘坐公交。'
        body['requirements']['travel_modes'] = ['public_transit']
        original = stub.model

        def normalize_with_walk(request):
            status, response, headers = original(request)
            if request['messages'][0]['content'].startswith('normalize '):
                value = json.loads(response['choices'][0]['message']['content'])
                value['travel_modes'] = ['walk']
                response['choices'][0]['message']['content'] = json.dumps(value)
            return status, response, headers

        stub.model = normalize_with_walk
        headers = auth(client, origin)
        run_id = submit(client, headers, thread(client, headers), body)['run_id']
        result = poll(client, headers, run_id)
        code = (result['error'] or {}).get('error', {}).get('code')
        return {'pass': code == 'CLARIFICATION_REQUIRED', 'status': result['status'],
                'error': code, 'draft_saved': result['result'] is not None,
                'model_calls': result['usage']['model_calls']}


def timestamp(engine):
    with api(engine) as (client, origin, stub, _):
        body = request_body()
        body['requirements']['arrival_at'] = str(int(datetime.fromisoformat(body['requirements']['arrival_at']).timestamp()))
        headers = auth(client, origin)
        tid = thread(client, headers)
        response = client.post(f'/api/threads/{tid}/runs',
                               headers={**headers, 'Idempotency-Key': str(uuid4())}, json=body)
        run = poll(client, headers, response.json()['run_id']) if response.status_code == 202 else None
        return {'pass': response.status_code == 422, 'input_arrival_at': body['requirements']['arrival_at'],
                'http': response.status_code, 'status': run['status'] if run else None,
                'loopback_requests': len(stub.stub.requests)}


def lost_lock(engine):
    prefix = f'tm:test:review_p007_{uuid4().hex}:'
    cache = redis.Redis.from_url(settings_for(engine).redis_url.get_secret_value())
    try:
        with server() as stub:
            fixture = Hangzhou(stub)
            original = fixture.model
            entered, release = Event(), Event()

            def block_first(request):
                if not entered.is_set():
                    entered.set()
                    if not release.wait(25):
                        raise RuntimeError('review probe timed out')
                return original(request)

            fixture.model = block_first
            with running_api(engine, stub.url, prefix) as (old, client, origin):
                first, second = auth(client, origin), auth(client, origin)
                old_run = submit(client, first, thread(client, first))['run_id']
                try:
                    assert entered.wait(8)
                    # Limit fault injection to the advisory lock session in the disposable test DB.
                    with engine.connect() as connection:
                        assert connection.scalar(text('SELECT current_database()')).startswith('tm_p002_test_')
                        targets = connection.scalars(text("""
                            SELECT pid FROM pg_locks WHERE locktype='advisory' AND granted AND objsubid=1
                            AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                            AND classid=(:k >> 32)::oid AND objid=(:k & 4294967295)::oid
                        """), {'k': OWNER_LOCK}).all()
                        assert len(targets) == 1
                        assert connection.scalar(text('SELECT pg_terminate_backend(:pid, 3000)'), {'pid': targets[0]})
                    with running_api(engine, stub.url, prefix) as (_, new, _):
                        observed = new.get(f'/api/runs/{old_run}', headers=first).json()
                        tid = thread(new, second)
                        response = new.post(f'/api/threads/{tid}/runs',
                            headers={**second, 'Idempotency-Key': str(uuid4())}, json=request_body())
                        new_result = poll(new, second, response.json()['run_id']) if response.status_code == 202 else None
                        alive = old.poll() is None
                        return {'pass': (not alive) or (response.status_code == 503 and observed['status'] == 'RUNNING'),
                                'old_process_alive': alive, 'old_request_still_in_flight': not release.is_set(),
                                'old_run_status': observed['status'],
                                'old_run_error': (observed['error'] or {}).get('error', {}).get('code'),
                                'second_submit_http': response.status_code,
                                'second_run_status': new_result['status'] if new_result else None}
                finally:
                    release.set()
    finally:
        keys = list(cache.scan_iter(match=prefix + '*'))
        if keys:
            cache.delete(*keys)
        cache.close()


def publish_boundary(engine, cancel):
    with api(engine) as (client, origin, _, planner):
        headers = auth(client, origin)
        entered, release = Event(), Event()
        publish = planner.store.publish
        append = UserResources.append_event

        def delayed(*args):
            entered.set()
            assert release.wait(8)
            return publish(*args)

        def fail_before_terminal(repo, run_id, event_type, payload):
            if event_type == 'run.completed':
                raise RuntimeError('review-only injected rollback')
            return append(repo, run_id, event_type, payload)

        hook = patch.object(planner.store, 'publish', delayed) if cancel else patch.object(
            UserResources, 'append_event', fail_before_terminal)
        with hook:
            run_id = submit(client, headers, thread(client, headers))['run_id']
            if cancel:
                try:
                    assert entered.wait(10)
                    response = client.post(f'/api/runs/{run_id}/cancel', headers=headers)
                    assert response.status_code == 202
                finally:
                    release.set()
            observed = poll(client, headers, run_id)
            _, messages, revisions, events = verify_terminal(engine, run_id,
                'CANCELLED' if cancel else 'FAILED', None if cancel else 'failure')
            return {'pass': True, 'status': observed['status'], 'revisions': len(revisions),
                    'final_replies': sum(item.emission_key == 'final_answer' for item in messages),
                    'last_event': events[-1].type, 'usage_rows': len(rows(engine, Usage, run_id))}


if __name__ == '__main__':
    with isolated_database() as db:
        result = {'cancel_before_publish': publish_boundary(db, True), 'rollback_during_publish': publish_boundary(db, False),
                  'lost_owner_session': lost_lock(db), 'conflicting_travel_modes': conflict(db),
                  'invalid_timestamp': timestamp(db)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(int(not all(item['pass'] for item in result.values())))
