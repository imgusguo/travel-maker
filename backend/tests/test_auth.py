"""Real HTTP + disposable PostgreSQL + uniquely namespaced project Redis.

ACL faults affect only test connections. No FLUSH, project DB truncation or
server-wide fault injection. No cookie/password/hash/CSRF values in evidence.
"""
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Barrier, Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy import event, func, select, text, update
from sqlalchemy.engine import make_url

from app.auth.service import AuthError, AuthService
from app.config import load_settings, Settings
from app.main import create_app
from app.persistence.database import transaction
from app.persistence.models import AuthSession, User
from tests.test_health_integration import LOOP_OPTIONS, validate_error

PASSWORD = 'FIXTURE password never logged 123'
NEW_PASSWORD = 'FIXTURE changed password 456'
AUTH_RESULTS = []
AUTH_OBSERVATIONS = []


@pytest.fixture
def auth_env(persistence_engine):
    settings = load_settings().model_copy(update={
        'app_env': 'test', 'database_url': load_settings().database_url.__class__(
            persistence_engine.url.render_as_string(hide_password=False)),
    })
    app = create_app(settings)
    with TestClient(app, backend_options=LOOP_OPTIONS, client=('198.51.100.9', 50000)) as client:
        service = app.state.auth
        prefix = 'tm:test:p003_' + uuid4().hex + ':'
        service.prefix = service.limits.prefix = prefix
        headers = {'Origin': settings.frontend_origin, 'X-Travel-Client': 'web', 'Content-Type': 'application/json'}
        try:
            yield client, service, headers
        finally:
            keys = list(service.redis.scan_iter(match=prefix+'*'))
            if keys:
                service.redis.delete(*keys)
            assert not list(service.redis.scan_iter(match=prefix+'*'))
            AUTH_RESULTS.append({'redis_namespace': prefix, 'cleaned_owned_keys': len(keys), 'cleanup': 'PASS'})


def register(client, headers, username=None, password=PASSWORD):
    username = username or 'fixture_' + uuid4().hex[:12]
    response = client.post('/api/auth/register', headers=headers, json=dict(username=username, password=password))
    assert response.status_code == 201, response.text
    return response.json()['username']


def login(client, headers, username, password=PASSWORD):
    if client.cookies.get('tm_session'):
        current = client.get('/api/me')
        if current.status_code == 200:
            headers = session_headers(headers, current.json()['csrf_token'])
    response = client.post('/api/auth/login', headers=headers, json=dict(username=username, password=password))
    assert response.status_code == 200, response.text
    return response.json()['csrf_token']


def session_headers(headers, csrf):
    return {**headers, 'X-CSRF-Token': csrf}


@contextmanager
def redis_acl(service, denied):
    root = service.redis
    name, secret = 'p003_'+uuid4().hex, secrets.token_urlsafe(32)
    root.execute_command('ACL', 'SETUSER', name, 'on', '>'+secret, '~'+service.prefix+'*', '+@all', '-'+denied)
    source = make_url(service.settings.redis_url.get_secret_value()).set(username=name, password=secret)
    limited = Redis.from_url(source.render_as_string(hide_password=False), decode_responses=True,
        socket_connect_timeout=1, socket_timeout=1)
    service.redis = service.limits.redis = limited
    try:
        yield root
    finally:
        service.redis = service.limits.redis = root
        limited.close()
        root.execute_command('ACL', 'DELUSER', name)


def test_auth_http_normal_chain_cookie_revocation_and_scope(auth_env, caplog):
    client, service, headers = auth_env
    username = register(client, headers, ' Ｔｅｓｔ_User ')
    assert username == 'test_user' and not client.cookies
    csrf = login(client, headers, 'TEST_USER')
    raw = client.cookies.get('tm_session')
    response = client.get('/api/me')
    assert response.status_code == 200 and set(response.json()) == {'user_id', 'username', 'csrf_token'}
    assert response.json()['csrf_token'] == csrf
    principal = service.authenticate(raw)
    assert str(principal.scope.user_id) == response.json()['user_id']
    with transaction(service.engine) as session:
        stored = session.get(AuthSession, principal.session_digest)
        user = session.get(User, principal.user_id)
        assert stored.revoked_at is None and stored.session_digest != raw
        assert user.password_hash.startswith('$argon2id$v=19$m=19456,t=2,p=1$')
        assert PASSWORD not in user.password_hash
    old = service.redis.get(service.session_key(principal.session_digest))
    logout = client.post('/api/auth/logout', headers=session_headers(headers, csrf))
    assert logout.status_code == 204 and not logout.content
    assert 'Max-Age=0' in logout.headers['set-cookie']
    assert service.redis.get(service.session_key(principal.session_digest)) is None
    service.redis.set(service.session_key(principal.session_digest), old, ex=60)
    client.cookies.set('tm_session', raw)
    assert client.get('/api/me').status_code == 401
    assert PASSWORD not in caplog.text and raw not in caplog.text and csrf not in caplog.text


def test_cookie_attributes_no_cache_and_request_contracts(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    response = client.post('/api/auth/login', headers=headers, json={'username': name, 'password': PASSWORD})
    cookie = response.headers['set-cookie'].lower()
    assert 'httponly' in cookie and 'path=/' in cookie and 'samesite=lax' in cookie
    assert 'domain=' not in cookie and 'secure' not in cookie and 'max-age=604800' in cookie
    for response in [response, client.get('/api/me'), client.post('/api/auth/register', headers=session_headers(headers, response.json()['csrf_token']),
            json={'username': name, 'password': PASSWORD, 'user_id': str(uuid4())})]:
        assert response.headers['cache-control'] == 'no-store'
        assert PASSWORD not in response.text and 'password_hash' not in response.text
    assert response.status_code == 422
    validate_error(response.json())
    for raw in [b'{', b'\xff']:
        response = client.post('/api/auth/register', headers=session_headers(headers,
            client.get('/api/me').json()['csrf_token']), content=raw)
        assert response.status_code == 422
        validate_error(response.json())


@pytest.mark.parametrize('size,accepted', [(14, False), (15, True), (128, True), (129, False)])
def test_password_boundaries(auth_env, size, accepted):
    client, service, headers = auth_env
    password = 'x'*size
    response = client.post('/api/auth/register', headers=headers,
        json={'username': 'fixture_'+uuid4().hex[:12], 'password': password})
    assert response.status_code == (201 if accepted else 422)
    if not accepted:
        assert password not in response.text


def test_password_is_not_trimmed_or_unicode_normalized(auth_env):
    client, service, headers = auth_env
    password = '  FIXTURE e\u0301 password 123  '
    name = register(client, headers, password=password)
    for wrong in [password.strip(), password.replace('e\u0301', '\u00e9')]:
        assert client.post('/api/auth/login', headers=headers, json={'username': name, 'password': wrong}).status_code == 401
    login(client, headers, name, password)


def test_concurrent_normalized_registration_uses_unique_constraint(auth_env):
    client, service, headers = auth_env
    barrier = Barrier(2)
    def action(name):
        barrier.wait(timeout=5)
        return client.post('/api/auth/register', headers=headers, json={'username': name, 'password': PASSWORD})
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(action, ['concurrent_user', 'ＣＯＮＣＵＲＲＥＮＴ_user']))
    assert sorted(r.status_code for r in responses) == [201, 409]
    rejected = next(r for r in responses if r.status_code == 409)
    assert rejected.json()['error']['code'] == 'USERNAME_TAKEN'
    with transaction(service.engine) as session:
        assert session.scalar(select(func.count()).select_from(User).where(User.username_normalized == 'concurrent_user')) == 1


def test_failed_login_unknown_and_disabled_have_same_error(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    wrong = client.post('/api/auth/login', headers=headers, json={'username': name, 'password': 'wrong'})
    missing = client.post('/api/auth/login', headers=headers, json={'username': 'missing_account', 'password': 'wrong'})
    with transaction(service.engine) as session:
        session.execute(update(User).where(User.username_normalized == name).values(status='DISABLED'))
    disabled = client.post('/api/auth/login', headers=headers, json={'username': name, 'password': PASSWORD})
    assert all(r.status_code == 401 for r in [wrong, missing, disabled])
    assert wrong.json()['error'] == missing.json()['error'] == disabled.json()['error']


@pytest.mark.parametrize('expiry', ['absolute', 'idle'])
def test_session_expiry_with_controlled_time(auth_env, expiry):
    client, service, headers = auth_env
    name = register(client, headers)
    login(client, headers, name)
    service.clock = lambda: time.time() + (604801 if expiry == 'absolute' else 1801)
    assert client.get('/api/me').status_code == 401
    # An expired cookie may remain in the browser; it must not trap login.
    assert client.post('/api/auth/login', headers=headers,
        json={'username': name, 'password': PASSWORD}).status_code == 200


def test_missing_forged_corrupt_and_disabled_sessions(auth_env):
    client, service, headers = auth_env
    assert client.get('/api/me').status_code == 401
    client.cookies.set('tm_session', secrets.token_urlsafe(32))
    assert client.get('/api/me').status_code == 401
    client.cookies.clear()
    name = register(client, headers)
    login(client, headers, name)
    principal = service.authenticate(client.cookies.get('tm_session'))
    with transaction(service.engine) as session:
        session.execute(update(User).where(User.user_id == principal.user_id).values(status='DISABLED'))
    assert client.get('/api/me').status_code == 401
    service.redis.set(service.session_key(principal.session_digest), '{"user_id":2}', ex=30)
    assert client.get('/api/me').status_code == 401


def test_renewal_stays_inside_absolute_expiry(auth_env):
    client, service, headers = auth_env
    service.settings = service.settings.model_copy(update={'session_absolute_seconds': 5, 'session_idle_seconds': 5})
    now = time.time()
    service.clock = lambda: now
    name = register(client, headers)
    def elapsed_during_insert(connection, cursor, statement, parameters, context, many):
        if statement.startswith('INSERT INTO auth_sessions'):
            service.clock = lambda: now+2
    event.listen(service.engine, 'after_cursor_execute', elapsed_during_insert)
    try:
        login(client, headers, name)
    finally:
        event.remove(service.engine, 'after_cursor_execute', elapsed_during_insert)
    from app.auth.security import digest
    key = service.session_key(digest(client.cookies.get('tm_session')))
    assert 0 < service.redis.pttl(key) <= 3000
    service.clock = lambda: now+4.5
    assert client.get('/api/me').status_code == 200
    assert 0 < service.redis.pttl(key) <= 500
    service.clock = lambda: now+5
    assert client.get('/api/me').status_code == 401


def test_password_change_invalidates_all_sessions_and_old_snapshot(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    csrf = login(client, headers, name)
    first_cookie = client.cookies.get('tm_session')
    first = service.authenticate(first_cookie)
    snapshot = service.redis.get(service.session_key(first.session_digest))
    login(client, headers, name)
    second_cookie = client.cookies.get('tm_session')
    client.cookies.clear()
    client.cookies.set('tm_session', first_cookie, domain='testserver.local', path='/')
    bad = client.post('/api/me/password', headers=session_headers(headers, csrf),
        json={'old_password': 'wrong', 'new_password': NEW_PASSWORD})
    assert bad.status_code == 401
    response = client.post('/api/me/password', headers=session_headers(headers, csrf),
        json={'old_password': PASSWORD, 'new_password': NEW_PASSWORD})
    assert response.status_code == 204
    assert not list(client.cookies.keys())
    service.redis.set(service.session_key(first.session_digest), snapshot, ex=60)
    for value in [first_cookie, second_cookie]:
        client.cookies.clear()
        client.cookies.set('tm_session', value)
        assert client.get('/api/me').status_code == 401
    client.cookies.clear()
    assert client.post('/api/auth/login', headers=headers, json={'username': name, 'password': PASSWORD}).status_code == 401
    login(client, headers, name, NEW_PASSWORD)
    with transaction(service.engine) as session:
        assert session.get(User, first.user_id).auth_version == 2


@pytest.mark.parametrize('fault', ['missing_origin', 'wrong_origin', 'form', 'no_client', 'wrong_client'])
def test_public_write_policy(auth_env, fault):
    client, service, headers = auth_env
    headers = dict(headers)
    if fault == 'missing_origin': headers.pop('Origin')
    if fault == 'wrong_origin': headers['Origin'] = 'https://attacker.invalid'
    if fault == 'form': headers['Content-Type'] = 'application/x-www-form-urlencoded'
    if fault == 'no_client': headers.pop('X-Travel-Client')
    if fault == 'wrong_client': headers['X-Travel-Client'] = 'mobile'
    response = client.post('/api/auth/login', headers=headers, json={'username': 'fixture', 'password': PASSWORD})
    assert response.status_code == 403
    validate_error(response.json())


def test_csrf_binding_empty_logout_and_cors_preflight(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    csrf = login(client, headers, name)
    for path in ['/api/auth/login', '/api/auth/register']:
        assert client.post(path, headers=headers, json={'username': name, 'password': PASSWORD}).status_code == 403
    other_csrf = login(client, headers, name)
    assert client.post('/api/auth/logout', headers=session_headers(headers, csrf)).status_code == 403
    csrf = other_csrf
    for token in [None, 'bad', secrets.token_urlsafe(32)]:
        attempt = {**headers} if token is None else session_headers(headers, token)
        assert client.post('/api/auth/logout', headers=attempt).status_code == 403
    wrong_type = {**session_headers(headers, csrf), 'Content-Type': 'text/plain'}
    assert client.post('/api/auth/logout', headers=wrong_type).status_code == 403
    for origin, expected in [(headers['Origin'], 200), ('https://attacker.invalid', 400)]:
        response = client.options('/api/auth/login', headers={'Origin': origin,
            'Access-Control-Request-Method': 'POST',
            'Access-Control-Request-Headers': 'content-type,x-travel-client,x-csrf-token'})
        assert response.status_code == expected
        assert (response.headers.get('access-control-allow-origin') == origin) == (expected == 200)
        if expected == 200:
            assert response.headers['access-control-allow-credentials'] == 'true'
    response = client.get('/api/me', headers={'Origin': headers['Origin']})
    assert 'Retry-After' in response.headers['access-control-expose-headers']
    assert client.post('/api/auth/logout', headers=session_headers(headers, csrf)).status_code == 204


def test_login_username_limit_normalization_and_window_recovery(auth_env):
    client, service, headers = auth_env
    for i in range(5):
        name = 'Failure_User' if i%2 else ' Ｆａｉｌｕｒｅ_User '
        assert client.post('/api/auth/login', headers=headers, json={'username': name, 'password': 'wrong'}).status_code == 401
    response = client.post('/api/auth/login', headers=headers, json={'username': 'failure_user', 'password': 'wrong'})
    assert response.status_code == 429 and 1 <= int(response.headers['retry-after']) <= 900
    key = service.limits.key('login-user', 'failure_user')
    service.redis.pexpire(key, 1)
    time.sleep(0.02)
    assert client.post('/api/auth/login', headers=headers, json={'username': 'failure_user', 'password': 'wrong'}).status_code == 401


def test_success_does_not_erase_failures_and_forwarded_headers_do_not_bypass_ip_limit(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    assert client.post('/api/auth/login', headers=headers, json={'username': name, 'password': 'wrong'}).status_code == 401
    csrf = login(client, headers, name)
    assert service.redis.hget(service.limits.key('login-user', name), 'failures') == '1'
    headers = session_headers(headers, csrf)
    for i in range(8):
        response = client.post('/api/auth/login', headers={**headers, 'X-Forwarded-For': f'203.0.113.{i}', 'X-Real-IP': f'203.0.113.{i}'},
            json={'username': 'missing_'+str(i), 'password': 'wrong'})
        assert response.status_code == 401
    response = client.post('/api/auth/login', headers={**headers, 'X-Forwarded-For': '192.0.2.200'},
        json={'username': 'another_name', 'password': 'wrong'})
    assert response.status_code == 429
    service.redis.pexpire(service.limits.key('login-ip', '198.51.100.9'), 1)
    time.sleep(0.02)
    assert client.post('/api/auth/login', headers=headers, json={'username': 'window_recovered', 'password': 'wrong'}).status_code == 401


def test_protected_limit_and_concurrent_login_reservations_are_atomic(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    barrier = Barrier(8)
    def failure(_):
        barrier.wait(timeout=5)
        return client.post('/api/auth/login', headers=headers, json={'username': name, 'password': 'wrong'}).status_code
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(failure, range(8)))
    assert sorted(statuses) == [401]*5+[429]*3
    assert service.redis.hget(service.limits.key('login-user', name), 'failures') == '5'
    service.redis.delete(service.limits.key('login-user', name), service.limits.key('login-ip', '198.51.100.9'))
    login(client, headers, name)
    for _ in range(60):
        assert client.get('/api/me').status_code == 200
    response = client.get('/api/me')
    assert response.status_code == 429 and 1 <= int(response.headers['retry-after']) <= 60
    principal_id = next(service.redis.scan_iter(match=service.prefix+'ratelimit:protected-user:*'))
    service.redis.pexpire(principal_id, 1)
    time.sleep(0.02)
    assert client.get('/api/me').status_code == 200


def test_login_redis_write_failure_revokes_pg_record_without_cookie(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    with redis_acl(service, 'set'):
        response = client.post('/api/auth/login', headers=headers, json={'username': name, 'password': PASSWORD})
    assert response.status_code == 503 and 'set-cookie' not in response.headers
    with transaction(service.engine) as session:
        user = session.scalar(select(User).where(User.username_normalized == name))
        rows = session.scalars(select(AuthSession).where(AuthSession.user_id == user.user_id)).all()
        assert len(rows) == 1 and rows[0].revoked_at is not None
    login(client, headers, name)


def test_logout_redis_delete_failure_cannot_restore_authorization(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    csrf = login(client, headers, name)
    raw = client.cookies.get('tm_session')
    with redis_acl(service, 'del'):
        response = client.post('/api/auth/logout', headers=session_headers(headers, csrf))
    assert response.status_code == 204
    client.cookies.set('tm_session', raw)
    assert client.get('/api/me').status_code == 401


def test_pg_revocation_failure_is_503_and_does_not_claim_logout(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    csrf = login(client, headers, name)
    def disconnect(connection, cursor, statement, parameters, context, many):
        if statement.startswith('UPDATE auth_sessions SET'):
            # Kill THIS test connection at the actual revoke write, not the server.
            cursor.execute('SELECT pg_terminate_backend(pg_backend_pid())')
    event.listen(service.engine, 'before_cursor_execute', disconnect)
    try:
        response = client.post('/api/auth/logout', headers=session_headers(headers, csrf))
    finally:
        event.remove(service.engine, 'before_cursor_execute', disconnect)
    assert response.status_code == 503 and 'set-cookie' not in response.headers
    assert client.get('/api/me').status_code == 200


@pytest.mark.parametrize('fault', ['redis_read', 'redis_rate', 'postgres'])
def test_protected_dependency_faults_and_recovery(auth_env, fault):
    client, service, headers = auth_env
    name = register(client, headers)
    login(client, headers, name)
    if fault == 'postgres':
        engine = service.engine
        from app.persistence.database import make_engine
        from pydantic import SecretStr
        service.engine = make_engine(service.settings.model_copy(update={'database_url': SecretStr(
            engine.url.set(port=1).render_as_string(hide_password=False))}))
        try:
            response = client.get('/api/me')
        finally:
            service.engine.dispose()
            service.engine = engine
    else:
        with redis_acl(service, 'get' if fault == 'redis_read' else 'eval'):
            response = client.get('/api/me')
    assert response.status_code == 503 and response.headers['retry-after'] == '2'
    validate_error(response.json())
    assert client.get('/api/me').status_code == 200


def test_login_password_change_race_rechecks_verified_version(auth_env, monkeypatch):
    client, service, headers = auth_env
    name = register(client, headers)
    csrf = login(client, headers, name)
    ready, resume = Event(), Event()
    verify = service.passwords.verify
    def delayed(encoded, password):
        result = verify(encoded, password)
        if password == PASSWORD and not ready.is_set():
            ready.set()
            assert resume.wait(timeout=5)
        return result
    monkeypatch.setattr(service.passwords, 'verify', delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.post, '/api/auth/login', headers=session_headers(headers, csrf), json={'username': name, 'password': PASSWORD})
        assert ready.wait(timeout=5)
        # Prevent the change's own old-password check from waiting again.
        response = client.post('/api/me/password', headers=session_headers(headers, csrf),
            json={'old_password': PASSWORD, 'new_password': NEW_PASSWORD})
        resume.set()
        stale = future.result(timeout=10)
    assert response.status_code == 204 and stale.status_code == 401 and 'set-cookie' not in stale.headers
    login(client, headers, name, NEW_PASSWORD)


def test_logout_and_renewal_race_never_revives_session(auth_env):
    client, service, headers = auth_env
    name = register(client, headers)
    login(client, headers, name)
    raw = client.cookies.get('tm_session')
    principal = service.authenticate(raw)
    barrier = Barrier(2)
    def operation(renew):
        barrier.wait(timeout=5)
        try:
            service.authenticate(raw) if renew else service.logout(principal)
            return 'OK'
        except AuthError as error:
            return error.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(operation, [True, False]))
    assert results[1] == 'OK' and results[0] in ('OK', 'AUTH_REQUIRED')
    with pytest.raises(AuthError) as failure:
        service.authenticate(raw)
    assert failure.value.code == 'AUTH_REQUIRED'
    with pytest.raises(AuthError):
        with service.authorized_transaction(principal):
            pytest.fail('Cached principal must not authorize a future commit')


def test_delayed_renewal_read_cannot_restore_logged_out_snapshot(auth_env, monkeypatch):
    client, service, headers = auth_env
    name = register(client, headers)
    login(client, headers, name)
    raw = client.cookies.get('tm_session')
    principal = service.authenticate(raw)
    ready, resume = Event(), Event()
    read = service._read
    def delayed(session_digest):
        result = read(session_digest)
        if not ready.is_set():
            ready.set()
            assert resume.wait(timeout=5)
        return result
    monkeypatch.setattr(service, '_read', delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(service.authenticate, raw)
        assert ready.wait(timeout=5)
        try:
            service.logout(principal)
        finally:
            resume.set()
        with pytest.raises(AuthError) as failure:
            pending.result(timeout=10)
    assert failure.value.code == 'AUTH_REQUIRED'
    assert service.redis.get(service.session_key(principal.session_digest)) is None


def test_login_publication_after_password_change_cannot_authorize(auth_env, monkeypatch):
    client, service, headers = auth_env
    name = register(client, headers)
    csrf = login(client, headers, name)
    ready, resume = Event(), Event()
    store = service.redis.set
    def delayed(*args, **kwargs):
        ready.set()
        assert resume.wait(timeout=5)
        return store(*args, **kwargs)
    monkeypatch.setattr(service.redis, 'set', delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, '/api/auth/login', headers=session_headers(headers, csrf), json={'username': name, 'password': PASSWORD})
        assert ready.wait(timeout=5)
        try:
            response = client.post('/api/me/password', headers=session_headers(headers, csrf),
                json={'old_password': PASSWORD, 'new_password': NEW_PASSWORD})
        finally:
            resume.set()
        stale = pending.result(timeout=10)
    assert response.status_code == 204 and stale.status_code == 401
    assert 'set-cookie' not in stale.headers


def test_concurrent_redis_counter_cannot_exceed_limit(auth_env):
    client, service, headers = auth_env
    barrier = Barrier(8)
    def consume(_):
        barrier.wait(timeout=5)
        statuses = []
        for _ in range(10):
            try:
                service.limits.count('protected-user', 'FIXTURE concurrent key', 60, 60)
                statuses.append('OK')
            except AuthError as error:
                statuses.append(error.code)
        return statuses
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = sum(list(pool.map(consume, range(8))), [])
    assert statuses.count('OK') == 60 and statuses.count('RATE_LIMITED') == 20
    assert service.redis.get(service.limits.key('protected-user', 'FIXTURE concurrent key')) == '60'


def test_known_and_unknown_login_do_the_same_argon_work(auth_env, monkeypatch):
    import statistics
    client, service, headers = auth_env
    name = register(client, headers)
    verify = service.passwords.verify
    timings = {'known': [], 'unknown': []}
    def measured(encoded, password):
        started = time.perf_counter()
        result = verify(encoded, password)
        timings['known' if encoded is not None else 'unknown'].append((time.perf_counter()-started)*1000)
        return result
    monkeypatch.setattr(service.passwords, 'verify', measured)
    for _ in range(4):
        for username in [name, 'missing_timing_user']:
            response = client.post('/api/auth/login', headers=headers, json={'username': username, 'password': 'wrong'})
            assert response.status_code == 401
    assert all(len(samples) == 4 for samples in timings.values())
    AUTH_OBSERVATIONS.append({'scenario': 'known_and_unknown_login_argon_work',
        'samples_per_path': 4, 'median_ms': {key: statistics.median(values) for key, values in timings.items()},
        'scope': 'same configured Argon work; not a constant-time/network side-channel proof'})


def test_hash_resource_error_returns_safe_503(auth_env, monkeypatch):
    from argon2.exceptions import HashingError
    client, service, headers = auth_env
    def fail(self, password, **kwargs):
        raise HashingError('FIXTURE internal crypto diagnostic')
    monkeypatch.setattr(type(service.passwords.hasher), 'hash', fail)
    response = client.post('/api/auth/register', headers=headers,
        json={'username': 'crypto_unavailable', 'password': PASSWORD})
    assert response.status_code == 503
    assert PASSWORD not in response.text and 'FIXTURE internal' not in response.text
    validate_error(response.json())


def test_production_policy_rejects_insecure_configuration():
    from pydantic import ValidationError
    valid = load_settings().model_dump()
    with pytest.raises(ValidationError):
        Settings(**{**valid, 'app_env': 'production', 'cookie_secure': False})
    with pytest.raises(ValidationError):
        Settings(**{**valid, 'app_env': 'production', 'cookie_secure': True, 'allowed_origins': ['http://localhost:5173']})
    settings = Settings(**{**valid, 'app_env': 'production', 'cookie_secure': True,
        'allowed_origins': ['https://travel.example']})
    assert settings.cookie_secure


@pytest.mark.parametrize('name,value', [
    ('APP_ENV', 'production'), ('ALLOWED_ORIGINS', '["*"]'),
    ('ALLOWED_ORIGINS', 'not-json'), ('SESSION_IDLE_SECONDS', '0'),
    ('SESSION_ABSOLUTE_SECONDS', '0'),
])
def test_auth_invalid_configuration_is_safely_reported(monkeypatch, name, value):
    from app.config import ConfigurationError
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert value not in str(error.value)
