import base64
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import SecretStr
from sqlalchemy import event, func, select, text, update

from app.config import ROOT, load_settings
from app.main import create_app
from app.persistence.database import make_engine, transaction
from app.persistence.models import AuthSession, Base, Evidence, IdempotencyRecord, Memory, Message, Thread, Trip, TripRevision
from app.persistence.repositories import UserResources, request_fingerprint
from tests.business_support import seed_history
from tests.persistence_support import Actor
from tests.persistence_support import submission, end_fixture_run
from tests.test_auth import redis_acl
from tests.test_health_integration import LOOP_OPTIONS, validate_error
from tests.test_persistence import race

BUSINESS_RESULTS = []


@dataclass(frozen=True)
class HttpActor:
    actor: Actor
    headers: dict = field(repr=False)


@dataclass
class API:
    client: object
    service: object
    users: list[HttpActor]

    def call(self, method, path, expected=200, user=0, headers=None, **kwargs):
        selected = {**self.users[user].headers, **(headers or {})}
        result = self.client.request(method, path, headers=selected, **kwargs)
        assert result.status_code == expected
        assert result.headers['cache-control'] == 'no-store'
        if expected >= 400:
            validate_error(result.json())
        return result


@pytest.fixture
def api(persistence_engine):
    settings = load_settings().model_copy(update={'app_env': 'test', 'data_mode': 'FIXTURE',
        'database_url': SecretStr(persistence_engine.url.render_as_string(hide_password=False))})
    app = create_app(settings)
    with TestClient(app, backend_options=LOOP_OPTIONS, client=('198.51.100.44', 50000)) as client:
        service = app.state.auth
        prefix = 'tm:test:p004_'+uuid4().hex+':'
        service.prefix = service.limits.prefix = prefix
        users = []
        try:
            for _ in range(2):
                client.cookies.clear()
                headers = {'Origin': settings.frontend_origin, 'Content-Type': 'application/json', 'X-Travel-Client': 'web'}
                credentials = {'username': 'fixture_p004_'+uuid4().hex[:12], 'password': 'FIXTURE P004 password 123456'}
                assert client.post('/api/auth/register', headers=headers, json=credentials).status_code == 201
                logged = client.post('/api/auth/login', headers=headers, json=credentials)
                assert logged.status_code == 200
                raw = client.cookies.get('tm_session')
                principal = service.authenticate(raw)
                users.append(HttpActor(Actor(principal.user_id, principal.session_digest),
                    {**headers, 'Cookie': 'tm_session='+raw, 'X-CSRF-Token': logged.json()['csrf_token']}))
            client.cookies.clear()
            yield API(client, service, users)
        finally:
            keys = list(service.redis.scan_iter(match=prefix+'*'))
            if keys:
                service.redis.delete(*keys)
            assert not list(service.redis.scan_iter(match=prefix+'*'))
            BUSINESS_RESULTS.append({'owned_namespace': prefix, 'cleaned_keys': len(keys),
                'registered_and_logged_in_users': len(users), 'cleanup': 'PASS'})


def seed(api, user=0, **kwargs):
    with transaction(api.service.engine) as session:
        return seed_history(session, api.users[user].actor, **kwargs)


def validate(schema, value):
    catalog = json.loads((ROOT/'contracts/p0.schema.json').read_text(encoding='utf-8'))
    Draft202012Validator({**catalog, '$ref': '#/$defs/'+schema}, format_checker=FormatChecker()).validate(value)


def test_four_preferences_cas_tombstone_recreate_and_isolation(api):
    values = {'pace': 'RELAXED', 'max_walk_minutes_per_day': 0,
              'dietary_restrictions': ['素食', 'no peanuts'], 'prefer_indoor': True}
    assert api.call('GET', '/api/me/memories').json() == {'items': [], 'versions': []}
    for key, value in values.items():
        response = api.call('PUT', '/api/me/memories/'+key,
            json={'scope': 'GLOBAL', 'expected_version': 0, 'value': value}).json()
        validate('Preference', response)
        assert response['version'] == 1 and response['confirmed'] is True and response['source'] == 'MANUAL'
    assert api.call('GET', '/api/me/memories', user=1).json() == {'items': [], 'versions': []}
    api.call('PUT', '/api/me/memories/max_walk_minutes_per_day', json={'scope': 'GLOBAL', 'expected_version': 1, 'value': 720})
    api.call('DELETE', '/api/me/memories/pace?expected_version=1', expected=204)
    api.call('DELETE', '/api/me/memories/pace?expected_version=1', expected=204)
    api.call('DELETE', '/api/me/memories/pace?expected_version=2', expected=204)
    state = api.call('GET', '/api/me/memories').json()
    assert not any(row['key'] == 'pace' for row in state['items'])
    assert {'key': 'pace', 'version': 2, 'deleted': True} in state['versions']
    api.call('PUT', '/api/me/memories/pace', expected=409, json={'scope': 'GLOBAL', 'expected_version': 0, 'value': 'COMPACT'})
    restored = api.call('PUT', '/api/me/memories/pace', json={'scope': 'GLOBAL', 'expected_version': 2, 'value': 'COMPACT'}).json()
    assert restored['version'] == 3
    api.call('DELETE', '/api/me/memories/pace?expected_version=1', expected=409)


@pytest.mark.parametrize('key,value,extras', [
    ('unknown', True, {}), ('prefer_indoor', 1, {}), ('prefer_indoor', 'true', {}),
    ('max_walk_minutes_per_day', True, {}), ('max_walk_minutes_per_day', '60', {}),
    ('max_walk_minutes_per_day', 1.0, {}), ('max_walk_minutes_per_day', -1, {}),
    ('max_walk_minutes_per_day', 721, {}), ('pace', 'relaxed', {}), ('pace', False, {}),
    ('dietary_restrictions', ['a', 'a'], {}), ('dietary_restrictions', [''], {}),
    ('dietary_restrictions', ['x'*101], {}), ('dietary_restrictions', [str(i) for i in range(21)], {}),
    ('dietary_restrictions', [1], {}), ('pace', 'RELAXED', {'scope': 'THREAD'}),
    ('pace', 'RELAXED', {'owner_user_id': str(uuid4())}), ('pace', 'RELAXED', {'expected_version': True}),
])
def test_preference_input_strictness(api, key, value, extras):
    body = {'scope': 'GLOBAL', 'expected_version': 0, 'value': value, **extras}
    api.call('PUT', '/api/me/memories/'+key, expected=422, json=body)
    assert api.call('GET', '/api/me/memories').json()['items'] == []


def test_preference_empty_and_maximum_arrays_preserve_input_order(api):
    values = ['项目'+str(i) for i in range(20)]
    assert api.call('PUT', '/api/me/memories/dietary_restrictions', json={'scope': 'GLOBAL', 'expected_version': 0, 'value': values}).json()['value'] == values
    assert api.call('PUT', '/api/me/memories/dietary_restrictions', json={'scope': 'GLOBAL', 'expected_version': 1, 'value': []}).json()['value'] == []


def test_thread_http_idempotency_serial_concurrent_conflicting_and_cross_user(api):
    key = str(uuid4())
    headers = {'Idempotency-Key': key}
    original = api.call('POST', '/api/threads', expected=201, headers=headers, json={'title': '[FIXTURE] same thread'}).json()
    assert api.call('POST', '/api/threads', expected=201, headers=headers, json={'title': '[FIXTURE] same thread'}).json() == original
    assert api.call('POST', '/api/threads', expected=409, headers=headers, json={'title': 'different'}).json()['error']['code'] == 'IDEMPOTENCY_CONFLICT'
    other = api.call('POST', '/api/threads', expected=201, user=1, headers=headers, json={'title': '[FIXTURE] other user'}).json()
    assert other['thread_id'] != original['thread_id']
    fresh, barrier = str(uuid4()), Barrier(2)
    def create(_):
        barrier.wait(timeout=5)
        return api.call('POST', '/api/threads', expected=201, headers={'Idempotency-Key': fresh}, json={'title': '[FIXTURE] concurrent'}).json()
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(create, range(2)))
    assert responses[0] == responses[1]
    with transaction(api.service.engine) as session:
        assert session.scalar(select(func.count()).select_from(Thread).where(Thread.user_id == api.users[0].actor.user_id)) == 2
        session.execute(update(Thread).where(Thread.thread_id == UUID(original['thread_id'])).values(title='[FIXTURE] renamed by setup'))
    assert api.call('POST', '/api/threads', expected=201, headers=headers, json={'title': '[FIXTURE] same thread'}).json() == original


@pytest.mark.parametrize('header', [None, 'not-uuid', uuid4().hex])
def test_thread_requires_canonical_idempotency_key(api, header):
    api.call('POST', '/api/threads', expected=422,
        headers={} if header is None else {'Idempotency-Key': header}, json={'title': '[FIXTURE] rejected'})


def test_thread_and_idempotency_failure_roll_back_together(api):
    def fail(connection, cursor, statement, parameters, context, many):
        if statement.startswith('INSERT INTO idempotency_records'):
            cursor.execute('SELECT pg_terminate_backend(pg_backend_pid())')
    event.listen(api.service.engine, 'before_cursor_execute', fail)
    key = str(uuid4())
    try:
        api.call('POST', '/api/threads', expected=503, headers={'Idempotency-Key': key}, json={'title': '[FIXTURE] rollback'})
    finally:
        event.remove(api.service.engine, 'before_cursor_execute', fail)
    with transaction(api.service.engine) as session:
        for model in [Thread, IdempotencyRecord]:
            assert session.scalar(select(func.count()).select_from(model).where(model.user_id == api.users[0].actor.user_id)) == 0
    api.call('POST', '/api/threads', expected=201, headers={'Idempotency-Key': key}, json={'title': '[FIXTURE] rollback'})


def test_real_history_projections_references_two_axes_and_cross_user_404(api):
    own, other = seed(api), seed(api, 1)
    msgs = api.call('GET', f"/api/threads/{own['thread']}/messages").json()
    assert [row['message_id'] for row in msgs['items']] == [str(i) for i in own['message_ids']]
    for row in msgs['items']:
        validate('Message', row)
        assert '[FIXTURE]' in row['content']
        assert not {'user_id', 'request_hash', 'client_message_id', 'emission_key'} & row.keys()
    detail = api.call('GET', f"/api/trips/{own['trip']}").json()
    validate('TripRevision', detail)
    assert detail['revision'] == 3 and detail['itinerary']['data_origin'] == 'FIXTURE'
    assert 'schema_version' not in detail and 'schema_version' not in detail['verification_report']
    assert detail['verification_report']['fact_status'] == 'PARTIAL'
    trips = api.call('GET', '/api/trips').json()['items']
    assert len(trips) == 1 and trips[0]['trip_id'] == str(own['trip'])
    assert trips[0]['data_origin'] == 'FIXTURE' and trips[0]['quality']['fact_status'] == 'PARTIAL'
    for target in [other['trip'], uuid4()]:
        for suffix in ['', '/revisions', '/revisions/1']:
            api.call('GET', f'/api/trips/{target}'+suffix, expected=404)
    api.call('GET', f"/api/threads/{other['thread']}/messages", expected=404)
    api.call('GET', f"/api/trips/{own['trip']}/revisions/999", expected=404)
    assert api.call('GET', '/api/trips', user=1).json()['items'][0]['trip_id'] == str(other['trip'])


def test_tied_timestamp_keyset_and_sequence_pages(api):
    with transaction(api.service.engine) as session:
        first = seed_history(session, api.users[0].actor)
        second = seed_history(session, api.users[0].actor, revisions=1)
        repo = UserResources(session, api.users[0].actor.scope)
        extra = [repo.create_thread('[FIXTURE] tied '+str(i)).thread_id for i in range(3)]
        expected_threads = sorted([first['thread'], second['thread'], *extra], reverse=True)
    def pages(path, id_key):
        result, cursor = [], None
        for _ in range(10):
            query = {'limit': 1, **({'cursor': cursor} if cursor is not None else {})}
            page = api.call('GET', path, params=query).json()
            result.extend(row[id_key] for row in page['items'])
            cursor = page['next_cursor']
            if cursor is None:
                return result
        pytest.fail('Pagination must terminate')
    assert pages('/api/threads', 'thread_id') == [str(i) for i in expected_threads]
    assert pages('/api/trips', 'trip_id') == [str(i) for i in sorted([first['trip'], second['trip']], reverse=True)]
    assert pages(f"/api/trips/{first['trip']}/revisions", 'revision') == first['revision_order']
    after, found = 0, []
    while True:
        page = api.call('GET', f"/api/threads/{first['thread']}/messages", params={'limit': 2, 'after_sequence': after}).json()
        found.extend(row['message_id'] for row in page['items'])
        if page['next_cursor'] is None:
            break
        assert page['next_cursor'] == page['items'][-1]['sequence']
        after = page['next_cursor']
    assert found == [str(i) for i in first['message_ids']]


def test_cursor_rejects_tampering_cross_user_kind_resource_and_key_rotation(api):
    own = seed(api)
    second = seed(api)
    token = api.call('GET', '/api/threads?limit=1').json()['next_cursor']
    assert token and 'user_id' not in json.loads(base64.urlsafe_b64decode(token.split('.')[0]+'='*(-len(token.split('.')[0])%4)))
    for bad in ['bad', '', '💥', token[:-1]+('0' if token[-1] != '0' else '1'), token.split('.')[0]+'=.'+token.split('.')[1]]:
        api.call('GET', '/api/threads', expected=422, params={'cursor': bad})
    api.call('GET', '/api/threads', user=1, expected=422, params={'cursor': token})
    api.call('GET', '/api/trips', expected=422, params={'cursor': token})
    revision_token = api.call('GET', f"/api/trips/{own['trip']}/revisions?limit=1").json()['next_cursor']
    api.call('GET', f"/api/trips/{second['trip']}/revisions", expected=422, params={'cursor': revision_token})
    api.client.app.state.cursors._key = b'x'*32
    api.call('GET', '/api/threads', expected=422, params={'cursor': token})


@pytest.mark.parametrize('query', ['limit=0', 'limit=101', 'limit=true', 'limit=1.0', 'limit=-1', 'limit=2&limit=3', 'user_id=00000000-0000-0000-0000-000000000000'])
def test_invalid_pagination_query(api, query):
    api.call('GET', '/api/threads?'+query, expected=422)
    api.call('GET', '/api/trips?'+query, expected=422)


def test_empty_pages_message_and_delete_query_boundaries(api):
    assert api.call('GET', '/api/threads?limit=100').json() == {'items': [], 'next_cursor': None}
    assert api.call('GET', '/api/trips').json() == {'items': [], 'next_cursor': None}
    thread = api.call('POST', '/api/threads', expected=201, headers={'Idempotency-Key': str(uuid4())}, json={'title': '[FIXTURE] empty'}).json()['thread_id']
    assert api.call('GET', f'/api/threads/{thread}/messages?after_sequence=0').json() == {'items': [], 'next_cursor': None}
    for query in ['after_sequence=-1', 'after_sequence=true', 'after_sequence=1.0', 'limit=101']:
        api.call('GET', f'/api/threads/{thread}/messages?'+query, expected=422)
    for query in ['', 'expected_version=-1', 'expected_version=true', 'expected_version=1.0', 'expected_version=0&scope=THREAD']:
        api.call('DELETE', '/api/me/memories/pace?'+query, expected=422)
    api.call('DELETE', '/api/me/memories/pace?expected_version=0', expected=404)


@pytest.mark.parametrize('scenario', ['create', 'update', 'delete', 'update_delete'])
def test_independent_pg_preference_races(api, scenario):
    actor = api.users[0].actor
    if scenario != 'create':
        with transaction(api.service.engine) as session:
            UserResources(session, actor.scope).put_preference('pace', 'BALANCED', 0)
    def action(session, index):
        repo = UserResources(session, actor.scope)
        if scenario == 'delete' or (scenario == 'update_delete' and index == 1):
            return repo.delete_preference('pace', 1)
        return repo.put_preference('pace', ['RELAXED', 'COMPACT'][index], 0 if scenario == 'create' else 1).version
    results = race(api.service.engine, 'p004_preference_'+scenario, [lambda s, i=i: action(s, i) for i in range(2)])
    assert sorted(row['result'] for row in results) == (['OK', 'OK'] if scenario == 'delete' else ['OK', 'PREFERENCE_CONFLICT'])
    with transaction(api.service.engine) as session:
        row = session.scalar(select(Memory).where(Memory.user_id == actor.user_id))
        assert row.version == (1 if scenario == 'create' else 2)
        if scenario == 'delete':
            assert row.deleted_at is not None and row.value is None


@pytest.mark.parametrize('same_content', [True, False])
def test_independent_pg_thread_idempotency_races(api, same_content):
    actor, key = api.users[0].actor, uuid4()
    def action(session, index):
        value, replayed = UserResources(session, actor.scope).create_thread_idempotent(
            '[FIXTURE] idem '+str(0 if same_content else index), key)
        return {'payload': value, 'replayed': replayed}
    results = race(api.service.engine, 'p004_thread_idempotency_'+str(same_content), [lambda s, i=i: action(s, i) for i in range(2)])
    if same_content:
        assert all(row['result'] == 'OK' for row in results)
        assert results[0]['value']['payload'] == results[1]['value']['payload']
        assert sorted(row['value']['replayed'] for row in results) == [False, True]
    else:
        assert sorted(row['result'] for row in results) == ['IDEMPOTENCY_CONFLICT', 'OK']
    with transaction(api.service.engine) as session:
        for model in [Thread, IdempotencyRecord]:
            assert session.scalar(select(func.count()).select_from(model).where(model.user_id == actor.user_id)) == 1


def test_cached_response_does_not_skip_authorization_commit_recheck(api, monkeypatch):
    key, body = str(uuid4()), {'title': '[FIXTURE] authenticated replay'}
    api.call('POST', '/api/threads', expected=201, headers={'Idempotency-Key': key}, json=body)
    original = api.service.authenticate
    def revoke_after_verification(*args, **kwargs):
        principal = original(*args, **kwargs)
        with transaction(api.service.engine) as session:
            session.execute(update(AuthSession).where(AuthSession.session_digest == principal.session_digest)
                .values(revoked_at=datetime.now(timezone.utc)))
        return principal
    monkeypatch.setattr(api.service, 'authenticate', revoke_after_verification)
    api.call('POST', '/api/threads', expected=401, headers={'Idempotency-Key': key}, json=body)
    api.call('PUT', '/api/me/memories/pace', expected=401, json={'scope': 'GLOBAL', 'value': 'RELAXED', 'expected_version': 0})


def test_read_only_queries_and_existing_message_dedup_in_storage(api):
    ids, actor = seed(api), api.users[0].actor
    with transaction(api.service.engine) as session:
        repo = UserResources(session, actor.scope)
        message = repo.get_message(ids['input'])
        payload = {'text': message.content}
        replay, found = repo.record_run_submission(ids['thread'], message.client_message_id, uuid4(),
            request_fingerprint(payload), message.content, payload, actor.digest, 1)
        assert found and replay.run_id == ids['run']
        row, found = repo.append_assistant_message(ids['run'], 'fixture_answer_0', '[FIXTURE] answer 0',
            repo.get_message(ids['assistant']).references_json)
        assert found and row.message_id == ids['assistant']
    def witness():
        with transaction(api.service.engine) as session:
            return {table.name: hashlib.sha256(json.dumps([dict(row) for row in session.execute(select(table)).mappings()],
                sort_keys=True, default=str).encode()).hexdigest() for table in Base.metadata.sorted_tables}
    before = witness()
    writes = []
    def watch(connection, cursor, statement, parameters, context, many):
        if statement.lstrip().split(' ', 1)[0].upper() in ('INSERT', 'UPDATE', 'DELETE'):
            writes.append(statement.split(' ', 2)[:2])
    event.listen(api.service.engine, 'before_cursor_execute', watch)
    try:
        for _ in range(2):
            for path in ['/api/me/memories', '/api/threads', f"/api/threads/{ids['thread']}/messages",
                         '/api/trips', f"/api/trips/{ids['trip']}", f"/api/trips/{ids['trip']}/revisions",
                         f"/api/trips/{ids['trip']}/revisions/1"]:
                api.call('GET', path)
    finally:
        event.remove(api.service.engine, 'before_cursor_execute', watch)
    assert writes == [] and witness() == before


def test_cors_writes_unknown_fields_and_forbidden_future_routes(api):
    origin = api.users[0].headers['Origin']
    for method in ['PUT', 'DELETE', 'POST']:
        response = api.client.options('/api/me/memories/pace', headers={'Origin': origin,
            'Access-Control-Request-Method': method, 'Access-Control-Request-Headers': 'Content-Type,X-CSRF-Token,Idempotency-Key'})
        assert response.status_code == 200 and response.headers['access-control-allow-origin'] == origin
    for method, path, kwargs in [
        ('PUT', '/api/me/memories/pace', {'json': {'scope': 'GLOBAL', 'expected_version': 0, 'value': 'RELAXED'}}),
        ('DELETE', '/api/me/memories/pace?expected_version=0', {}),
        ('POST', '/api/threads', {'headers': {'Idempotency-Key': str(uuid4())}, 'json': {'title': '[FIXTURE] CSRF'}}),
    ]:
        headers = {**api.users[0].headers, **kwargs.pop('headers', {})}
        headers.pop('X-CSRF-Token')
        assert api.client.request(method, path, headers=headers, **kwargs).status_code == 403
    api.call('POST', '/api/threads', expected=422, headers={'Idempotency-Key': str(uuid4())},
        json={'title': '[FIXTURE] rejected owner', 'user_id': str(api.users[1].actor.user_id)})
    paths = api.client.get('/openapi.json').json()['paths']
    assert {path for path in paths if '/runs' in path} == {
        '/api/threads/{thread_id}/runs', '/api/runs/{run_id}', '/api/runs/{run_id}/cancel'}
    assert {path for path in paths if '/proposals' in path} == {
        '/api/proposals/{proposal_id}', '/api/proposals/{proposal_id}/confirm'}
    assert not any('/checks' in path for path in paths)
    for path in ['/api/threads', '/api/me/memories/{key}', '/api/trips/{trip_id}']:
        for operation in paths[path].values():
            assert all(str(status) in operation['responses'] for status in (401, 403, 422, 429, 503))


@pytest.mark.parametrize('dependency', ['redis', 'postgres'])
def test_private_dependency_faults_recover_without_writes(api, dependency):
    if dependency == 'redis':
        with redis_acl(api.service, 'get'):
            api.call('GET', '/api/threads', expected=503)
            api.call('PUT', '/api/me/memories/pace', expected=503,
                json={'scope': 'GLOBAL', 'expected_version': 0, 'value': 'RELAXED'})
    else:
        original = api.service.engine
        api.service.engine = make_engine(api.service.settings.model_copy(update={'database_url': SecretStr(
            original.url.set(port=1).render_as_string(hide_password=False))}))
        try:
            api.call('GET', '/api/trips', expected=503)
        finally:
            api.service.engine.dispose()
            api.service.engine = original
    assert api.call('GET', '/api/me/memories').json() == {'items': [], 'versions': []}


def test_later_reference_owner_change_is_not_exposed_by_reads(api):
    own, foreign = seed(api), seed(api, 1)
    with transaction(api.service.engine) as session:
        session.execute(update(Evidence).where(Evidence.evidence_id == own['evidence'][0]).values(
            user_id=api.users[1].actor.user_id, run_id=foreign['run']))
    # Write guards were never disabled. The target changed later through this
    # privileged fixture operation; reads must still enforce current ownership.
    for path in [f"/api/threads/{own['thread']}/messages", f"/api/trips/{own['trip']}"]:
        response = api.call('GET', path, expected=404)
        assert str(own['evidence'][0]) not in response.text


def test_invalid_stored_snapshot_returns_safe_error_instead_of_internal_json(api):
    marker = 'FIXTURE_INTERNAL_FIELD_MUST_NOT_LEAK'
    with transaction(api.service.engine) as session:
        actor = api.users[0].actor
        run = submission(session, actor, content='[FIXTURE] invalid public shape')
        repo = UserResources(session, actor.scope)
        revision, _ = repo.create_trip_revision(run.thread_id, run.run_id, '[FIXTURE] invalid public shape',
            {'internal_debug': marker}, {'internal_debug': marker})
        end_fixture_run(session, run)
        trip_id = revision.trip_id
    response = api.call('GET', f'/api/trips/{trip_id}', expected=503)
    assert marker not in response.text and 'internal_debug' not in response.text


def test_trip_list_uses_bounded_join_and_json_scalar_projection(api):
    seed(api)
    statements = []
    def collect(connection, cursor, statement, parameters, context, many):
        if statement.startswith('SELECT trips.trip_id'):
            statements.append(statement)
    event.listen(api.service.engine, 'before_cursor_execute', collect)
    try:
        api.call('GET', '/api/trips?limit=1')
    finally:
        event.remove(api.service.engine, 'before_cursor_execute', collect)
    assert len(statements) == 1
    assert 'JOIN trip_revisions' in statements[0] and 'LIMIT' in statements[0] and 'OFFSET' not in statements[0]
    assert ' ->> ' in statements[0] and 'trip_revisions.itinerary_json,' not in statements[0]


def test_all_new_interfaces_require_real_authentication(api):
    paths = [
        ('GET', '/api/me/memories', {}),
        ('PUT', '/api/me/memories/pace', {'json': {'scope': 'GLOBAL', 'expected_version': 0, 'value': 'RELAXED'}}),
        ('DELETE', '/api/me/memories/pace?expected_version=0', {}),
        ('POST', '/api/threads', {'json': {'title': '[FIXTURE] unauthenticated'}, 'headers': {'Idempotency-Key': str(uuid4())}}),
        ('GET', '/api/threads', {}), ('GET', f'/api/threads/{uuid4()}/messages', {}),
        ('GET', '/api/trips', {}), ('GET', f'/api/trips/{uuid4()}', {}),
        ('GET', f'/api/trips/{uuid4()}/revisions', {}), ('GET', f'/api/trips/{uuid4()}/revisions/1', {}),
    ]
    headers = {key: value for key, value in api.users[0].headers.items() if key not in ('Cookie', 'X-CSRF-Token')}
    for method, path, options in paths:
        response = api.client.request(method, path, headers={**headers, **options.pop('headers', {})}, **options)
        assert response.status_code == 401
        validate_error(response.json())


@pytest.mark.parametrize('value', [None, '', 'short', 'g'*64])
def test_cursor_secret_configuration_is_required_and_safe(monkeypatch, value):
    from app.config import ConfigurationError
    # Avoid falling back to the real local key when testing a missing field.
    if value is None:
        from tests.test_config import VALID
        monkeypatch.setenv('TM_ENV_FILE', str(ROOT/'.local/nonexistent-p004-env'))
        for name, configured in VALID.items():
            if name != 'CURSOR_SIGNING_KEY': monkeypatch.setenv(name, configured)
        monkeypatch.delenv('CURSOR_SIGNING_KEY', raising=False)
    else:
        monkeypatch.setenv('CURSOR_SIGNING_KEY', value)
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert 'cursor_signing_key' in str(error.value)
    if value:
        assert value not in str(error.value)
