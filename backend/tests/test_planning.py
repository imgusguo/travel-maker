"""P0-07 integration using real PG and Redis and loopback HTTP providers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from threading import Barrier, Event
import time
from uuid import UUID, uuid4

import httpx
import pytest
import redis
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import SecretStr
from sqlalchemy import select, text

from app.config import ROOT, load_settings
from app.domain.contracts import Itinerary, VerificationReport
from app.execution.contracts import Policy
from app.execution.ledger import utcnow
from app.main import create_app
from app.persistence.database import transaction
from app.persistence.models import Artifact, ContextSnapshot, Evidence, IdempotencyRecord, Message, Run, RunEvent, TripRevision, Usage
from app.planning.context import ContextBuilder
from app.planning.contracts import DayDraft, GenerateRequest
from app.planning.store import OWNER_LOCK, PlanningFailure
from tests.planning_support import Hangzhou, FIXED_AT, planning_options, request_body
from tests.provider_stub import server
from tests.test_health_integration import LOOP_OPTIONS

TERMINAL_EVENTS = {'run.completed', 'run.failed', 'run.cancelled'}
CATALOG = json.loads((ROOT / 'contracts/p0.schema.json').read_text(encoding='utf-8'))


def validate(name, value):
    Draft202012Validator({**CATALOG, '$ref': f'#/$defs/{name}'}, format_checker=FormatChecker()).validate(value)


def auth(client, origin):
    client.cookies.clear()
    headers = {'Origin': origin, 'X-Travel-Client': 'web', 'Content-Type': 'application/json'}
    credentials = {'username': 'fixture_p007_' + uuid4().hex[:12], 'password': 'FIXTURE p007 test password'}
    assert client.post('/api/auth/register', headers=headers, json=credentials).status_code == 201
    logged = client.post('/api/auth/login', headers=headers, json=credentials)
    assert logged.status_code == 200
    raw_cookie = client.cookies.get('tm_session')
    client.cookies.clear()
    return {**headers, 'X-CSRF-Token': logged.json()['csrf_token'], 'Cookie': f'tm_session={raw_cookie}'}


def thread(client, headers):
    response = client.post('/api/threads', headers={**headers, 'Idempotency-Key': str(uuid4())}, json={'title': 'FIXTURE 杭州'})
    assert response.status_code == 201
    return response.json()['thread_id']


def submit(client, headers, thread_id, body=None, key=None, expected=202):
    response = client.post(f'/api/threads/{thread_id}/runs', headers={**headers, 'Idempotency-Key': key or str(uuid4())},
                           json=request_body() if body is None else body)
    assert response.status_code == expected, response.text
    return response.json()


def poll(client, headers, run_id):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        response = client.get(f'/api/runs/{run_id}', headers=headers)
        assert response.status_code == 200, response.text
        row = response.json()
        if row['status'] in {'SUCCEEDED', 'FAILED', 'CANCELLED'}:
            validate('RunView', row)
            return row
        time.sleep(.12)
    raise AssertionError(row)


def settings_for(engine):
    return load_settings().model_copy(update={'app_env': 'test', 'data_mode': 'FIXTURE',
        'database_url': SecretStr(engine.url.render_as_string(hide_password=False))})


@contextmanager
def api(persistence_engine, *, settings_overrides=None, **options):
    settings = settings_for(persistence_engine).model_copy(update=settings_overrides or {})
    with server() as stub:
        fixture = Hangzhou(stub)
        app = create_app(settings, planning_options=planning_options(stub.url, **options))
        with TestClient(app, backend_options=LOOP_OPTIONS) as client:
            service = app.state.auth
            prefix = 'tm:test:p007_' + uuid4().hex + ':'
            service.prefix = service.limits.prefix = prefix
            app.state.planning.executor.prefix = prefix + 'tool_cache:'
            try:
                yield client, settings.frontend_origin, fixture, app.state.planning
            finally:
                keys = list(service.redis.scan_iter(match=prefix + '*'))
                if keys:
                    service.redis.delete(*keys)
                assert not list(service.redis.scan_iter(match=prefix + '*'))


def rows(engine, model, run_id):
    with transaction(engine) as session:
        column = model.source_run_id if model is TripRevision else model.run_id
        return list(session.scalars(select(model).where(column == UUID(run_id))))


def verify_terminal(engine, run_id, status, emission):
    run, = rows(engine, Run, run_id)
    messages = sorted(rows(engine, Message, run_id), key=lambda item: item.sequence)
    revisions = rows(engine, TripRevision, run_id)
    events = sorted(rows(engine, RunEvent, run_id), key=lambda event: event.sequence)
    assert run.status == status and run.stage == 'FINISHED'
    assert [event.sequence for event in events] == list(range(1, len(events) + 1))
    assert [event.type for event in events if event.type in TERMINAL_EVENTS] == [
        {'SUCCEEDED': 'run.completed', 'CANCELLED': 'run.cancelled', 'FAILED': 'run.failed'}[status]]
    assert messages[0].message_id == run.input_message_id and messages[0].role == 'user'
    assert [item.emission_key for item in messages[1:]] == ([emission] if emission else [])
    assert len(revisions) == (status == 'SUCCEEDED')
    return run, messages, revisions, events


def test_hangzhou_main_path(persistence_engine):
    with api(persistence_engine) as (client, origin, fixture, planning):
        headers = auth(client, origin)
        thread_id = thread(client, headers)
        body, key = request_body(), str(uuid4())
        assert client.put('/api/me/memories/pace', headers=headers,
                          json={'value': 'COMPACT', 'expected_version': 0, 'scope': 'GLOBAL'}).status_code == 200
        accepted = submit(client, headers, thread_id, body, key)
        run_id = accepted['run_id']
        assert accepted == {'run_id': run_id, 'thread_id': thread_id, 'status': 'QUEUED',
                            'message_id': accepted['message_id'], 'status_url': f'/api/runs/{run_id}'}
        result = poll(client, headers, run_id)
        assert result['status'] == 'SUCCEEDED', json.dumps({
                'error': result['error'], 'stages':[r.payload.get('stage') for r in rows(persistence_engine, RunEvent, run_id) if r.type == 'stage.changed'],
                'paths':[r['path'] for r in fixture.stub.requests]},ensure_ascii=False)
        assert submit(client, headers, thread_id, body, key) == accepted
        assert submit(client, headers, thread_id, body) == accepted
        changed = {**body, 'text': body['text'] + '!'}
        assert submit(client, headers, thread_id, changed, key, 409)['error']['code'] == 'IDEMPOTENCY_CONFLICT'
        assert submit(client, headers, thread_id, changed, expected=409)['error']['code'] == 'IDEMPOTENCY_CONFLICT'
        with transaction(persistence_engine) as session:
            records = list(session.scalars(select(IdempotencyRecord).where(IdempotencyRecord.resource_id == UUID(run_id))))
        assert len(records) == 2
        assert all(r.response_status == 202 and r.response_json == {'schema_version': 'p0.v1', **accepted} for r in records)

        trip_id = result['result']['trip_id']
        revision = client.get(f'/api/trips/{trip_id}/revisions/1', headers=headers).json()
        validate('TripRevision', revision)
        assert client.get(f'/api/trips/{trip_id}', headers=headers).json() == revision
        assert client.get(f'/api/trips/{trip_id}/revisions', headers=headers).json()['items'][0]['data_origin'] == 'FIXTURE'
        messages = client.get(f'/api/threads/{thread_id}/messages', headers=headers).json()['items']
        assert [item['role'] for item in messages] == ['user', 'assistant']
        assert messages[0]['content'] == body['text'] and messages[0]['message_id'] == accepted['message_id']
        assert 'FIXTURE' in messages[1]['content']
        itinerary, report = revision['itinerary'], revision['verification_report']
        assert itinerary['data_origin'] == 'FIXTURE'
        assert itinerary['requirements']['constraints']['pace'] == 'RELAXED'
        assert sum(len(day['stops']) for day in itinerary['days']) == 6
        assert sum(len(day['route_legs']) for day in itinerary['days']) == 3
        assert report['cost_summary']['estimated_minor'] == 39000
        assert report['cost_summary']['unknown_item_count'] == 3
        assert {'BUDGET_INCOMPLETE', 'OPENING_UNKNOWN'} <= {issue['rule_code'] for issue in report['issues']}
        assert report['structure_status'] == 'WARN' and report['fact_status'] == 'PARTIAL'
        assert 'Lodging transfers' in report['unverified_items']
        assert 'extract_web_content_item: error (COVERAGE_OR_ACCESS_LIMIT)' in report['unverified_items']

        run, pg_messages, revisions, events = verify_terminal(persistence_engine, run_id, 'SUCCEEDED', 'final_answer')
        assert str(pg_messages[1].message_id) == messages[1]['message_id']
        assert str(revisions[0].trip_id) == trip_id and str(revisions[0].source_run_id) == run_id
        assert str(run.input_message_id) == accepted['message_id']
        assert result['result'] == events[-1].payload['result']
        assert [e.payload['stage'] for e in events if e.type == 'stage.changed'] == [
            'NORMALIZING', 'READING_PREFERENCES', 'RESEARCHING', 'GROUNDING', 'BUILDING_CONTEXT',
            'PLANNING', 'CHECKING', 'SAVING']
        assert len([e for e in events if e.type == 'day.ready' and e.payload['provisional']]) == 3
        contexts = rows(persistence_engine, ContextSnapshot, run_id)
        evidence = rows(persistence_engine, Evidence, run_id)
        usage = rows(persistence_engine, Usage, run_id)
        artifacts = rows(persistence_engine, Artifact, run_id)
        assert len(contexts) == result['usage']['model_calls'] == 6
        assert all(s.requirements_version == 1 and s.model_ref == 'fixture-structured' for s in contexts)
        assert any(s.evidence_ids for s in contexts) and all(s.token_budget == 12000 for s in contexts)
        assert sum(u.input_tokens or 0 for u in usage) == result['usage']['input_tokens'] == 72
        assert sum(u.output_tokens or 0 for u in usage) == result['usage']['output_tokens'] == 48
        assert {'REQUIREMENTS', 'CONTEXT_SNAPSHOT', 'VERIFICATION_REPORT', 'TRIP_REVISION', 'USAGE', 'EVIDENCE'} == {x.kind for x in artifacts}
        assert run.usage_ref in {row.usage_id for row in usage}
        assert {item.data_origin for item in evidence} == {'FIXTURE'}
        assert set(revisions[0].evidence_ids) == {item.evidence_id for item in evidence}
        assert {entry['status'] for item in evidence if item.normalized_json['operation'] == 'extract_web_content'
                for entry in item.normalized_json['data']['items']} == {'hit', 'error'}
        terminal = client.post(f'/api/runs/{run_id}/cancel', headers=headers)
        assert terminal.status_code == 409 and terminal.json()['error']['code'] == 'CANCEL_TOO_LATE'

        principal = planning.auth.authenticate(headers['Cookie'].split('=', 1)[1])
        plan = Itinerary.model_validate(itinerary)
        checked = VerificationReport.model_validate(report)
        refs = revisions[0].evidence_ids
        with ThreadPoolExecutor(max_workers=2) as worker:
            futures = [worker.submit(planning.store.publish, principal, UUID(run_id), plan, checked,
                       refs, utcnow() + timedelta(seconds=5)) for _ in range(2)]
        assert [future.result() for future in futures] == [result['result']] * 2
        verify_terminal(persistence_engine, run_id, 'SUCCEEDED', 'final_answer')

        output = os.environ.get('TM_P007_EVIDENCE')
        if output:
            Path(output).write_text(json.dumps({
                'accepted': accepted, 'poll': result, 'message_ids': [item['message_id'] for item in messages],
                'pg': {'run_id': run_id, 'message_ids': [str(m.message_id) for m in pg_messages],
                       'revision_id': str(revisions[0].revision_id), 'trip_id': trip_id,
                       'evidence_ids': [str(item.evidence_id) for item in evidence],
                       'snapshot_ids': [str(item.snapshot_id) for item in contexts],
                       'usage_ids': [str(item.usage_id) for item in usage], 'events': [event.type for event in events]},
                'reference_time': FIXED_AT.isoformat(), 'origin': itinerary['data_origin'],
                'stops': 6, 'routes': 3, 'cost_summary': report['cost_summary'],
                'issue_codes': sorted({issue['rule_code'] for issue in report['issues']}),
                'live_provider_calls': 0,
            }, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def test_context_preserves_hard_constraints_and_audits_trimming():
    hard = {'required': {'budget': 300000, 'must_visit': ['测试景点A']}}
    key, omitted = uuid4(), uuid4()
    context = ContextBuilder(6000).build('test', 'Use JSON', 'fixture', DayDraft, hard,
        evidence=[(omitted, 'A' * 10000), (key, 'small evidence')])
    assert '300000' in context.prompt and '测试景点A' in context.prompt
    assert context.evidence_ids == [key] and context.audit['omitted_counts']['evidence'] == 1
    assert context.audit['estimated_input_tokens'] <= context.budget
    with pytest.raises(PlanningFailure, match='BUDGET_EXHAUSTED'):
        ContextBuilder(6000).build('test', 'Use JSON', 'fixture', DayDraft, {'hard': 'A' * 10000})


def test_concurrent_admission_cross_user_and_late_cancel(persistence_engine):
    with api(persistence_engine) as (client, origin, fixture, _):
        first, other = auth(client, origin), auth(client, origin)
        thread_a, thread_b = thread(client, first), thread(client, first)
        started, release = Event(), Event()
        model = fixture.model

        def late(body):
            if body['messages'][0]['content'].startswith('normalize'):
                started.set()
                assert release.wait(10)
            return model(body)

        fixture.model = late
        barrier = Barrier(2)

        def attempt(thread_id):
            barrier.wait(timeout=5)
            return client.post(f'/api/threads/{thread_id}/runs', json=request_body(),
                               headers={**first, 'Idempotency-Key': str(uuid4())})

        with ThreadPoolExecutor(max_workers=2) as worker:
            replies = list(worker.map(attempt, [thread_a, thread_b]))
        try:
            assert sorted(r.status_code for r in replies) == [202, 409]
            rejected = next(r for r in replies if r.status_code == 409)
            assert rejected.json()['error']['code'] == 'RUN_CONFLICT'
            winner = next(r.json() for r in replies if r.status_code == 202)
            run_id = winner['run_id']
            assert started.wait(5)
            assert submit(client, first, winner['thread_id'],
                          {**request_body(), 'client_message_id': str(uuid4())},
                          expected=409)['error']['code'] == 'RUN_CONFLICT'
            assert client.get(f'/api/runs/{run_id}', headers=other).status_code == 404
            assert client.post(f'/api/runs/{run_id}/cancel', headers=other).status_code == 404
            assert submit(client, other, winner['thread_id'], expected=404)['error']['code'] == 'NOT_FOUND'
            assert client.post(f'/api/runs/{run_id}/cancel', headers={
                key: value for key, value in first.items() if key != 'X-CSRF-Token'
            }).status_code == 403
            response = client.post(f'/api/runs/{run_id}/cancel', headers=first)
            assert response.status_code == 202 and response.json()['status'] == 'CANCEL_REQUESTED'
        finally:
            release.set()
        assert poll(client, first, run_id)['status'] == 'CANCELLED'
        assert client.post(f'/api/runs/{run_id}/cancel', headers=first).status_code == 200
        verify_terminal(persistence_engine, run_id, 'CANCELLED', None)
        usage, = rows(persistence_engine, Usage, run_id)
        assert (usage.input_tokens, usage.output_tokens) == (12, 8)
        assert usage.audit_json['accepted'] is False
        assert not rows(persistence_engine, TripRevision, run_id)


def test_queue_cap_and_queued_cancel(persistence_engine):
    with api(persistence_engine) as (client, origin, fixture, _):
        users = [auth(client, origin) for _ in range(10)]
        threads = [thread(client, headers) for headers in users]
        started, release = Event(), Event()
        model = fixture.model

        def block(body):
            started.set()
            assert release.wait(12)
            return model(body)

        fixture.model = block
        running = submit(client, users[0], threads[0])['run_id']
        try:
            assert started.wait(5)
            queued = [submit(client, users[i], threads[i])['run_id'] for i in range(1, 9)]
            assert all(client.get(f'/api/runs/{run_id}', headers=users[i]).json()['status'] == 'QUEUED'
                       for i, run_id in enumerate(queued, 1))
            assert submit(client, users[9], threads[9], expected=429)['error']['code'] == 'RATE_LIMITED'
            for headers, run_id in zip(users[1:9], queued):
                cancelled = client.post(f'/api/runs/{run_id}/cancel', headers=headers)
                assert cancelled.status_code == 202 and cancelled.json()['status'] == 'CANCELLED'
                verify_terminal(persistence_engine, run_id, 'CANCELLED', None)
                assert not rows(persistence_engine, Usage, run_id)
            assert client.post(f'/api/runs/{running}/cancel', headers=users[0]).status_code == 202
        finally:
            release.set()
        assert poll(client, users[0], running)['status'] == 'CANCELLED'
        assert len(fixture.stub.requests) == 1


def test_generate_rate_limit_and_replay(persistence_engine):
    with api(persistence_engine) as (client, origin, _, _):
        headers = auth(client, origin)
        thread_id = thread(client, headers)
        requests = []
        for _ in range(5):
            body = {**request_body(), 'client_message_id': str(uuid4()), 'requirements': {
                'city': '杭州', 'timezone': 'Asia/Shanghai'}}
            key = str(uuid4())
            accepted = submit(client, headers, thread_id, body, key)
            run_id = accepted['run_id']
            done = poll(client, headers, run_id)
            assert done['error']['error']['code'] == 'CLARIFICATION_REQUIRED'
            _, messages, _, _ = verify_terminal(persistence_engine, run_id, 'FAILED', 'clarification')
            assert '抵达' in messages[-1].content and '每人预算' in messages[-1].content
            requests.append((key, body, accepted))
        new_body = {**request_body(), 'client_message_id': str(uuid4())}
        assert submit(client, headers, thread_id, new_body, expected=429)['error']['code'] == 'RATE_LIMITED'
        key, body, old = requests[0]
        assert submit(client, headers, thread_id, body, key) == old


@pytest.mark.parametrize('case,expected', [('invalid-model', 'INVALID_MODEL_OUTPUT'),
    ('exhausted', 'BUDGET_EXHAUSTED'), ('context-too-small', 'BUDGET_EXHAUSTED'), ('no-progress', 'INVALID_MODEL_OUTPUT'), ('conflicting', 'CLARIFICATION_REQUIRED')])
def test_failed_runs_remain_visible(persistence_engine, case, expected):
    options = {'policy': Policy(model=1)} if case == 'exhausted' else {}
    if case == 'context-too-small':
        options['settings_overrides'] = {'model_context_window_tokens': 5096}
    with api(persistence_engine, **options) as (client, origin, fixture, _):
        body = request_body()
        if case == 'invalid-model':
            fixture.model_override['normalize'] = lambda _: {'days': '3'}
        elif case == 'no-progress':
            for day in fixture.trip['days']:
                # Omit the required first label from itinerary drafts, with no repair progress.
                for stop in day['stops']:
                    if stop['label'] == '测试景点A':
                        stop['label'] = '测试景点G'
        elif case == 'conflicting':
            body['requirements']['departure_at'] = '2026-11-02T08:00:00+08:00'
        headers = auth(client, origin)
        run_id = submit(client, headers, thread(client, headers), body)['run_id']
        done = poll(client, headers, run_id)
        assert done['error']['error']['code'] == expected
        verify_terminal(persistence_engine, run_id, 'FAILED', 'clarification' if case == 'conflicting' else 'failure')
        nodes = [row['body']['messages'][0]['content'].split()[0] for row in fixture.stub.requests
                 if row['path'] == '/chat/completions']
        if case == 'no-progress':
            assert nodes.count('repair_day') == 1
        elif case == 'exhausted':
            assert nodes == ['normalize']
        elif case == 'context-too-small':
            assert not nodes and not rows(persistence_engine, Usage, run_id)
        elif case == 'invalid-model':
            usage, = rows(persistence_engine, Usage, run_id)
            assert (usage.input_tokens, usage.output_tokens, usage.status) == (12, 8, 'FAILED')


def test_final_change_rechecks_adjacent_routes_and_keeps_provider_gaps(persistence_engine):
    with api(persistence_engine) as (client, origin, fixture, _):
        fixture.final_change = True
        fixture.route_mode = 'taxi'
        fixture.missing.add('测试景点C')
        fixture.faulty.add('测试景点E')
        headers = auth(client, origin)
        run_id = submit(client, headers, thread(client, headers))['run_id']
        done = poll(client, headers, run_id)
        assert done['status'] == 'SUCCEEDED', done['error']
        trip = client.get(f"/api/trips/{done['result']['trip_id']}", headers=headers).json()
        first = trip['itinerary']['days'][0]
        assert [s['label'] for s in first['stops']] == ['测试景点A', '测试景点G']
        assert first['route_legs'][0]['costs'][0]['amount_minor'] is None
        queries = [row['query'] for row in fixture.stub.requests if row['path'] == '/v3/direction/driving']
        assert {row['destination'][0] for row in queries} == {'120.160000,30.250000', '120.210000,30.250000'}
        evidence = rows(persistence_engine, Evidence, run_id)
        routes = [item.normalized_json['data'] for item in evidence if item.kind == 'ROUTE']
        assert all(row['profile'] == 'driving_estimate_not_taxi_dispatch' and row['per_person_cost_minor'] is None
                   for row in routes)
        assert '出租车时长来自高德驾车估算。每人车费未知。' in trip['verification_report']['unverified_items']
        assert 'search_places: miss' in trip['verification_report']['unverified_items']
        assert 'search_places: error (UNAVAILABLE)' in trip['verification_report']['unverified_items']


def test_cancellation_and_publish_share_atomic_boundary(persistence_engine, monkeypatch):
    with api(persistence_engine) as (client, origin, _, planning):
        headers = auth(client, origin)
        ready, race = Event(), Barrier(2)
        publish = planning.store.publish

        def compete(*args):
            ready.set()
            race.wait(timeout=5)
            return publish(*args)

        monkeypatch.setattr(planning.store, 'publish', compete)
        run_id = submit(client, headers, thread(client, headers))['run_id']
        assert ready.wait(5)
        race.wait(timeout=5)
        cancelled = client.post(f'/api/runs/{run_id}/cancel', headers=headers)
        done = poll(client, headers, run_id)
        if cancelled.status_code == 409:
            assert cancelled.json()['error']['code'] == 'CANCEL_TOO_LATE'
            assert done['status'] == 'SUCCEEDED'
            verify_terminal(persistence_engine, run_id, 'SUCCEEDED', 'final_answer')
        else:
            assert cancelled.status_code == 202 and done['status'] == 'CANCELLED'
            verify_terminal(persistence_engine, run_id, 'CANCELLED', None)


@contextmanager
def running_api(engine, endpoint, prefix, *, lock_dir=None):
    settings = settings_for(engine)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    env = {**os.environ, 'APP_ENV': 'test', 'DATA_MODE': 'FIXTURE',
           'DATABASE_URL': settings.database_url.get_secret_value(),
           'REDIS_URL': settings.redis_url.get_secret_value(),
           'TM_P007_STUB': endpoint, 'TM_P007_PREFIX': prefix}
    if lock_dir is not None:
        env['PLANNING_LOCK_DIR'] = str(lock_dir)
    process = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'tests.planning_support:subprocess_app',
        '--factory', '--host', '127.0.0.1', '--port', str(port), '--no-proxy-headers', '--no-access-log'],
        cwd=ROOT / 'backend', env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=5, trust_env=False) as client:
            for _ in range(100):
                assert process.poll() is None, f'API exited {process.returncode}'
                try:
                    if client.get('/api/health/live').status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(.05)
            else:
                pytest.fail('API did not start')
            yield process, client, settings.frontend_origin
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@pytest.mark.parametrize('lose_database_lock', [False, True], ids=['normal-lock', 'lost-pg-session'])
def test_process_restart_reconciles_and_refuses_live_owner(persistence_engine, tmp_path, lose_database_lock):
    prefix = f'tm:test:p007_process_{uuid4().hex}:'
    cache = redis.Redis.from_url(settings_for(persistence_engine).redis_url.get_secret_value())
    try:
        with server() as stub:
            fixture = Hangzhou(stub)
            with running_api(persistence_engine, stub.url, prefix) as (old, client, origin):
                owner, other = auth(client, origin), auth(client, origin)
                owner_thread, other_thread = thread(client, owner), thread(client, other)
                completed = submit(client, owner, owner_thread)['run_id']
                prior = poll(client, owner, completed)
                assert prior['status'] == 'SUCCEEDED'
                saved_version_url = f"/api/trips/{prior['result']['trip_id']}/revisions/1"
                assert client.get(saved_version_url, headers=owner).status_code == 200

                started, release = Event(), Event()
                model = fixture.model

                def block(body):
                    started.set()
                    assert release.wait(12)
                    return model(body)

                fixture.model = block
                running = submit(client, owner, owner_thread, {
                    **request_body(), 'client_message_id': str(uuid4())})['run_id']
                try:
                    assert started.wait(5)
                    waiting = submit(client, other, other_thread)['run_id']
                    with running_api(persistence_engine, stub.url, prefix) as (contender, rejected, _):
                        assert rejected.get(f'/api/runs/{running}', headers=owner).json()['status'] == 'RUNNING'
                        refusal = submit(rejected, owner, owner_thread, {
                            **request_body(), 'client_message_id': str(uuid4())}, expected=503)
                        assert refusal['error']['code'] == 'DEPENDENCY_UNAVAILABLE'
                        assert contender.pid != old.pid and old.poll() is None
                    if lose_database_lock:
                        with transaction(persistence_engine) as session:
                            target = session.scalar(text("""
                                SELECT pid FROM pg_locks WHERE locktype='advisory' AND granted AND objsubid=1
                                AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                                AND classid=(:k >> 32)::oid AND objid=(:k & 4294967295)::oid
                            """), {'k': OWNER_LOCK})
                            assert target and session.scalar(text('SELECT pg_terminate_backend(:pid, 3000)'), {'pid': target})
                        # Exercise both the same filesystem and a different scope that can take the PG lock.
                        for other_dir in (None, tmp_path / 'different-owner-directory'):
                            with running_api(persistence_engine, stub.url, prefix, lock_dir=other_dir) as (_, refused, _):
                                assert refused.get(f'/api/runs/{running}', headers=owner).json()['status'] == 'RUNNING'
                                assert refused.get(f'/api/runs/{waiting}', headers=other).json()['status'] == 'QUEUED'
                                refusal = submit(refused, owner, owner_thread, {
                                    **request_body(), 'client_message_id': str(uuid4())}, expected=503)
                                assert refusal['error']['code'] == 'DEPENDENCY_UNAVAILABLE'
                        assert old.poll() is None and not release.is_set()
                    before = len(stub.requests)
                    old.kill()
                    assert old.wait(timeout=5) != 0 and old.poll() is not None
                finally:
                    release.set()

            with running_api(persistence_engine, stub.url, prefix) as (restarted, client, _):
                assert restarted.pid != old.pid
                for run_id, headers in [(running, owner), (waiting, other)]:
                    done = poll(client, headers, run_id)
                    assert done['error']['error']['code'] == 'EXECUTION_INTERRUPTED'
                    verify_terminal(persistence_engine, run_id, 'FAILED', 'interruption')
                usage, = rows(persistence_engine, Usage, running)
                assert usage.status == 'UNKNOWN' and usage.audit_json['outcome_code'] == 'EXECUTION_INTERRUPTED'
                assert not rows(persistence_engine, Usage, waiting)
                assert len(stub.requests) == before
                assert poll(client, owner, completed)['result'] == prior['result']
                assert client.get(saved_version_url, headers=owner).json()['itinerary']['data_origin'] == 'FIXTURE'
                verify_terminal(persistence_engine, completed, 'SUCCEEDED', 'final_answer')
                assert len(stub.requests) == before
    finally:
        keys = list(cache.scan_iter(match=prefix + '*'))
        if keys:
            cache.delete(*keys)
        assert not list(cache.scan_iter(match=prefix + '*'))
        cache.close()


def test_reconcile_existing_publication_without_emitting_again(persistence_engine):
    # Simulate a legacy/preexisting complete publication with an unrecorded run
    # outcome. The current publish path commits all these rows atomically.
    prefix = f'tm:test:p007_reconcile_{uuid4().hex}:'
    cache = redis.Redis.from_url(settings_for(persistence_engine).redis_url.get_secret_value())
    try:
        with server() as stub:
            Hangzhou(stub)
            with running_api(persistence_engine, stub.url, prefix) as (old, client, origin):
                headers = auth(client, origin)
                run_id = submit(client, headers, thread(client, headers))['run_id']
                result = poll(client, headers, run_id)
                assert result['status'] == 'SUCCEEDED'
                old.terminate()
                old.wait(timeout=8)
            with transaction(persistence_engine) as session:
                row = session.get(Run, UUID(run_id))
                row.status, row.stage, row.finished_at, row.result_ref = 'RUNNING', 'SAVING', None, None
            before = len(stub.requests)
            with running_api(persistence_engine, stub.url, prefix) as (_, client, _):
                assert poll(client, headers, run_id)['result'] == result['result']
                verify_terminal(persistence_engine, run_id, 'SUCCEEDED', 'final_answer')
                assert len(stub.requests) == before
    finally:
        keys = list(cache.scan_iter(match=prefix + '*'))
        if keys:
            cache.delete(*keys)
        cache.close()


def extract_with(fixture, **conditions):
    original = fixture.model

    def respond(request):
        status, body, headers = original(request)
        if request['messages'][0]['content'].startswith('normalize '):
            content = body['choices'][0]['message']
            value = json.loads(content['content'])
            constraints = conditions.get('constraints', {})
            value.update({key: entry for key, entry in conditions.items() if key != 'constraints'})
            value['constraints'].update(constraints)
            content['content'] = json.dumps(value)
        return status, body, headers

    fixture.model = respond


@pytest.mark.parametrize('conditions,label', [
    ({'travel_modes': ['walk']}, '交通方式'),
    ({'lodging': {'label': '另一家住宿', 'place_ref': None}}, '住宿'),
    ({'constraints': {'pace': 'COMPACT'}}, '旅行节奏'),
    ({'constraints': {'accessibility_notes': ['需要无障碍通道']}}, '无障碍需求'),
])
def test_overlapping_explicit_conditions_require_clarification(persistence_engine, conditions, label):
    with api(persistence_engine) as (client, origin, fixture, _):
        extract_with(fixture, **conditions)
        headers = auth(client, origin)
        body = request_body()
        body['requirements']['travel_modes'] = ['public_transit']
        run_id = submit(client, headers, thread(client, headers), body)['run_id']
        done = poll(client, headers, run_id)
        assert done['error']['error']['code'] == 'CLARIFICATION_REQUIRED'
        _, messages, _, events = verify_terminal(persistence_engine, run_id, 'FAILED', 'clarification')
        assert label in messages[1].content
        assert [req['path'] for req in fixture.stub.requests] == ['/chat/completions']
        assert not any(event.payload.get('stage') == 'RESEARCHING' for event in events)


def test_equivalent_explicit_conditions_override_saved_preferences(persistence_engine):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        for key, value in {'pace': 'COMPACT', 'max_walk_minutes_per_day': 10}.items():
            assert client.put(f'/api/me/memories/{key}', headers=headers,
                json={'scope': 'GLOBAL', 'expected_version': 0, 'value': value}).status_code == 200
        body = request_body()
        body['requirements']['arrival_at'] = '2026-11-02T01:00:00Z'
        requirements = body['requirements']
        extract_with(fixture, arrival_at='2026-11-02T09:00:00+08:00',
            departure_at='2026-11-04T10:00:00Z', travel_modes=list(reversed(requirements['travel_modes'])),
            budget={**requirements['budget'], 'included_categories': list(reversed(requirements['budget']['included_categories']))},
            constraints={'pace': 'RELAXED', 'max_walk_minutes_per_day': 60})
        run_id = submit(client, headers, thread(client, headers), body)['run_id']
        done = poll(client, headers, run_id)
        assert done['status'] == 'SUCCEEDED'
        run, _, _, _ = verify_terminal(persistence_engine, run_id, 'SUCCEEDED', 'final_answer')
        assert run.requirements_snapshot['constraints']['pace'] == 'RELAXED'
        assert run.requirements_snapshot['constraints']['max_walk_minutes_per_day'] == 60
        assert run.preference_snapshot == {'schema_version': 'p0.v1'}


@pytest.mark.parametrize('source', ['same', 'text_only', 'panel_only', 'omitted', 'panel_null'])
def test_lodging_preserves_nullable_place_reference(persistence_engine, source):
    with api(persistence_engine) as (client, origin, fixture, _):
        lodging = {'label': '西湖测试酒店', 'place_ref': None}
        body = request_body()
        if source in ('same', 'text_only'):
            body['text'] += '住西湖测试酒店。'
            extract_with(fixture, lodging=lodging)
        if source in ('same', 'panel_only'):
            body['requirements']['lodging'] = lodging
        elif source == 'panel_null':
            body['requirements']['lodging'] = None
        else:
            del body['requirements']['lodging']

        headers = auth(client, origin)
        run_id = submit(client, headers, thread(client, headers), body)['run_id']
        done = poll(client, headers, run_id)
        assert done['status'] == 'SUCCEEDED'
        run, _, _, _ = verify_terminal(persistence_engine, run_id, 'SUCCEEDED', 'final_answer')
        expected = None if source in ('omitted', 'panel_null') else lodging
        assert run.requirements_snapshot['lodging'] == expected
        history = client.get(f"/api/trips/{done['result']['trip_id']}", headers=headers)
        assert history.status_code == 200
        assert history.json()['itinerary']['requirements']['lodging'] == expected
        if source in ('text_only', 'omitted'):
            assert 'lodging' not in run.request_json['requirements']
        else:
            assert run.request_json['requirements']['lodging'] == expected


@pytest.mark.parametrize('field', ['arrival_at', 'departure_at'])
@pytest.mark.parametrize('value', ['1793581200', 1793581200, '2026-11-02T09:00:00',
                                    '2026-11-02 09:00:00+08:00', '2026-11-02T09:00:00+0800', None])
def test_raw_invalid_timestamps_rejected_before_persistence(persistence_engine, field, value):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        thread_id = thread(client, headers)
        body = request_body()
        body['requirements'][field] = value
        error = submit(client, headers, thread_id, body, expected=422)
        assert error['error']['code'] == 'INVALID_REQUEST'
        assert not fixture.stub.requests
        with transaction(persistence_engine) as session:
            for model in Run, Message:
                assert not session.scalar(select(model).where(model.thread_id == UUID(thread_id)))


def test_optional_trip_times_can_be_omitted(persistence_engine):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        run_id = submit(client, headers, thread(client, headers), {
            **request_body(), 'requirements': {'city': '杭州', 'timezone': 'Asia/Shanghai'}})['run_id']
        assert poll(client, headers, run_id)['error']['error']['code'] == 'CLARIFICATION_REQUIRED'
        run, _, _, _ = verify_terminal(persistence_engine, run_id, 'FAILED', 'clarification')
        assert 'arrival_at' not in run.request_json['requirements'] and 'departure_at' not in run.request_json['requirements']
        assert [req['path'] for req in fixture.stub.requests] == ['/chat/completions']
