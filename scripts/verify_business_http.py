"""Real P0-04 HTTP/restart verification in ONE disposable PostgreSQL database.

Local mode starts only its own API. Compose mode temporarily points this
project's backend at that database, then restores normal Compose configuration
BEFORE dropping the test DB. No production fixture-write endpoint is added.
"""
import argparse
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'backend'))

from redis import Redis
from sqlalchemy import select, text
from app.config import load_settings
from app.persistence.database import transaction
from app.persistence.models import AuthSession, User
from app.persistence.repositories import UserResources
from tests.business_support import seed_history
from tests.persistence_support import Actor, isolated_database, CREATED, CLEANED


def verify(args, evidence):
    (ROOT/'.local').mkdir(exist_ok=True)
    settings = load_settings()
    redis = Redis.from_url(settings.redis_url.get_secret_value(), decode_responses=True)
    process, log, override, changed_compose = None, None, None, False
    owned_keys, users = set(), []
    prefix = 'tm:test:'

    def compose(*command, temporary=False):
        files = ['-f', str(ROOT/'compose.yaml')]
        if temporary:
            files += ['-f', str(override)]
        result = subprocess.run(['docker', 'compose', *files, '--profile', 'full', *command], cwd=ROOT,
            capture_output=True, timeout=120)
        evidence.setdefault('compose_operations', []).append({'operation': list(command), 'temporary_database': temporary,
            'exit_code': result.returncode})
        if result.returncode:
            raise RuntimeError('Project Compose operation failed')

    def stop_local():
        nonlocal process
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            process = None

    def wait_ready():
        deadline = time.monotonic()+30
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(args.base_url+'/api/health/ready', timeout=3) as response:
                    if response.status == 200:
                        return
            except (urllib.error.URLError, TimeoutError):
                pass
            if process is not None and process.poll() is not None:
                raise RuntimeError('Owned API exited before readiness')
            time.sleep(0.2)
        raise RuntimeError('Readiness deadline exceeded')

    def process_id():
        if args.start_local:
            return process.pid
        return int(subprocess.check_output(['docker', 'inspect', '--format', '{{.State.Pid}}',
            'travel-maker-backend'], cwd=ROOT, text=True).strip())

    try:
        with isolated_database() as engine:
            def start_local():
                nonlocal process, log
                if log is None:
                    log = (ROOT/'.local/p004-local-server.txt').open('w', encoding='utf-8')
                env = {**os.environ, 'DATABASE_URL': engine.url.render_as_string(hide_password=False),
                    'APP_ENV': 'test', 'DATA_MODE': 'FIXTURE', 'FRONTEND_ORIGIN': args.origin,
                    'ALLOWED_ORIGINS': json.dumps([args.origin]),
                    'API_PORT': str(urllib.parse.urlsplit(args.base_url).port)}
                process = subprocess.Popen([str(ROOT/'backend/.venv/Scripts/python.exe'), '-m', 'app.serve'],
                    cwd=ROOT/'backend', env=env, stdout=log, stderr=log,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

            def call(user, method, path, status=200, payload=None, query=None, headers=None, label=None):
                url = args.base_url+path+('?' + urllib.parse.urlencode(query) if query else '')
                request_headers = {'Origin': args.origin, 'Content-Type': 'application/json',
                    'X-Travel-Client': 'web', **({'X-CSRF-Token': user['csrf']} if user.get('csrf') else {}), **(headers or {})}
                req = urllib.request.Request(url, method=method, headers=request_headers,
                    data=json.dumps(payload).encode() if payload is not None else None)
                try:
                    response = user['opener'].open(req, timeout=10)
                except urllib.error.HTTPError as error:
                    response = error
                with response:
                    body = response.read()
                    evidence['observations'].append({'method': method, 'path': path, 'operation': label or path,
                        'expected': status, 'actual': response.status})
                    if response.status != status:
                        raise RuntimeError('Unexpected business HTTP status')
                    if not path.startswith('/api/health/') and response.headers.get('Cache-Control') != 'no-store':
                        raise RuntimeError('Private response must be no-store')
                    return json.loads(body) if body else None

            def pages(user, path):
                result, cursor = [], None
                for _ in range(20):
                    page = call(user, 'GET', path, query={'limit': 2, **({'cursor': cursor} if cursor else {})})
                    result.extend(page['items'])
                    cursor = page['next_cursor']
                    if cursor is None:
                        return result
                raise RuntimeError('History page traversal did not terminate')

            def snapshot(user, history):
                messages, after = [], 0
                for _ in range(20):
                    page = call(user, 'GET', f"/api/threads/{history['thread']}/messages", query={'limit': 3, 'after_sequence': after})
                    messages.extend(page['items'])
                    if page['next_cursor'] is None:
                        break
                    after = page['next_cursor']
                else:
                    raise RuntimeError('Message traversal did not terminate')
                return {'memories': call(user, 'GET', '/api/me/memories'),
                    'threads': pages(user, '/api/threads'), 'messages': messages,
                    'trips': pages(user, '/api/trips'),
                    'current': call(user, 'GET', f"/api/trips/{history['trip']}"),
                    'revisions': pages(user, f"/api/trips/{history['trip']}/revisions"),
                    'first_revision': call(user, 'GET', f"/api/trips/{history['trip']}/revisions/1")}

            try:
                if args.start_local:
                    port = urllib.parse.urlsplit(args.base_url).port
                    with socket.socket() as sock:
                        if sock.connect_ex(('127.0.0.1', port)) == 0:
                            raise RuntimeError('Refusing to take over an existing local listener')
                    start_local()
                else:
                    override = ROOT/'.local'/('p004-compose-'+uuid4().hex+'.json')
                    override.write_text(json.dumps({'services': {'backend': {'environment': {
                        'DATABASE_URL': engine.url.set(host='postgres', port=5432).render_as_string(hide_password=False),
                        'APP_ENV': 'test', 'DATA_MODE': 'FIXTURE', 'FRONTEND_ORIGIN': args.origin,
                        'ALLOWED_ORIGINS': json.dumps([args.origin]),
                    }}}}), encoding='utf-8')
                    changed_compose = True
                    compose('up', '-d', '--no-deps', '--wait', 'backend', temporary=True)
                wait_ready()
                for _ in range(2):
                    jar = http.cookiejar.CookieJar()
                    user = {'opener': urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))}
                    users.append(user)
                    credentials = {'username': 'fixture_p004_'+uuid4().hex[:12], 'password': secrets.token_urlsafe(32)}
                    call(user, 'POST', '/api/auth/register', 201, credentials)
                    signed = call(user, 'POST', '/api/auth/login', 200, credentials)
                    if args.inject_failure_after_login:
                        # Assert finally can discover persisted identity even when
                        # local cookie/ID bookkeeping has not completed yet.
                        raise RuntimeError('Deliberate test-driver interruption after login')
                    user['id'], user['csrf'], user['name'] = UUID(signed['user_id']), signed['csrf_token'], credentials['username']
                    raw = next(cookie.value for cookie in jar if cookie.name == 'tm_session')
                    user['digest'] = hashlib.sha256(raw.encode()).hexdigest()
                    user['actor'] = Actor(user['id'], user['digest'])
                    for kind, identity in [('session', user['digest']), ('ratelimit:login-user', hashlib.sha256(user['name'].encode()).hexdigest()),
                                           ('ratelimit:protected-user', hashlib.sha256(str(user['id']).encode()).hexdigest())]:
                        owned_keys.add(prefix+kind+':'+identity)
                call(users[0], 'GET', '/api/health/live')
                call(users[0], 'GET', '/api/health/ready')
                call(users[0], 'GET', '/api/me')  # Auth response stays in memory only.
                key, payload = str(uuid4()), {'title': '[FIXTURE] actual HTTP history'}
                first = call(users[0], 'POST', '/api/threads', 201, payload, headers={'Idempotency-Key': key})
                replay = call(users[0], 'POST', '/api/threads', 201, payload, headers={'Idempotency-Key': key})
                if first != replay:
                    raise RuntimeError('Thread replay must preserve the original response')
                call(users[0], 'POST', '/api/threads', 409, {'title': '[FIXTURE] conflict'}, headers={'Idempotency-Key': key})
                other = call(users[1], 'POST', '/api/threads', 201, payload, headers={'Idempotency-Key': key})
                if first['thread_id'] == other['thread_id']:
                    raise RuntimeError('Users must not share an idempotency result')
                for user, value in zip(users, [True, False]):
                    call(user, 'PUT', '/api/me/memories/prefer_indoor', payload={'value': value, 'scope': 'GLOBAL', 'expected_version': 0})
                call(users[0], 'DELETE', '/api/me/memories/prefer_indoor', 204, query={'expected_version': 1})
                call(users[0], 'DELETE', '/api/me/memories/prefer_indoor', 204, query={'expected_version': 1})
                tombstone = call(users[0], 'GET', '/api/me/memories')
                if tombstone != {'items': [], 'versions': [{'key': 'prefer_indoor', 'version': 2, 'deleted': True}]}:
                    raise RuntimeError('Deleted preference must expose only tombstone version')
                call(users[0], 'PUT', '/api/me/memories/prefer_indoor', payload={'value': False, 'scope': 'GLOBAL', 'expected_version': 2})
                histories = []
                with transaction(engine) as session:
                    for user, created in zip(users, [first, other]):
                        meta = session.get(AuthSession, user['digest'])
                        if meta is None or meta.user_id != user['id'] or meta.revoked_at is not None:
                            raise RuntimeError('Fixture identity must originate in a real login')
                        histories.append(seed_history(session, user['actor'], UUID(created['thread_id']), revisions=3))
                        seed_history(session, user['actor'], revisions=1)
                        for index in range(2):
                            UserResources(session, user['actor'].scope).create_thread('[FIXTURE] tie '+str(index))
                for suffix in ['', '/revisions', '/revisions/1']:
                    call(users[0], 'GET', f"/api/trips/{histories[1]['trip']}"+suffix, 404)
                call(users[0], 'GET', f"/api/threads/{histories[1]['thread']}/messages", 404)
                first_page = call(users[0], 'GET', '/api/threads', query={'limit': 1})
                if first_page['next_cursor'] is None:
                    raise RuntimeError('Restart sample must have another page')
                before = snapshot(users[0], histories[0])
                refreshed = snapshot(users[0], histories[0])
                if before != refreshed:
                    raise RuntimeError('Repeated HTTP reads must preserve stored history')
                # Verify B owns distinct history with a real authenticated request.
                other_trip = call(users[1], 'GET', f"/api/trips/{histories[1]['trip']}")
                if other_trip['trip_id'] == before['current']['trip_id']:
                    raise RuntimeError('History ownership isolation failed')
                before_pid = process_id()
                if args.start_local:
                    stop_local()
                    start_local()
                else:
                    compose('restart', 'backend', temporary=True)
                wait_ready()
                after_pid = process_id()
                if before_pid == after_pid:
                    raise RuntimeError('Actual API restart must change process ID')
                continuation = call(users[0], 'GET', '/api/threads', query={'limit': 1, 'cursor': first_page['next_cursor']})
                after = snapshot(users[0], histories[0])
                if before != after or not continuation['items']:
                    raise RuntimeError('History/cursor must survive an actual API restart')
                for row in after['trips']:
                    if row['data_origin'] != 'FIXTURE' or row['quality']['fact_status'] != 'PARTIAL':
                        raise RuntimeError('Stored fixture provenance/quality must remain explicit')
                encode = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                evidence.update({'result': 'PASS', 'restart': {'before_pid': before_pid, 'after_pid': after_pid, 'changed': True},
                    'snapshot_before_sha256': encode(before), 'snapshot_after_sha256': encode(after),
                    'messages': {'ids': [row['message_id'] for row in after['messages']],
                                 'sequences': [row['sequence'] for row in after['messages']]},
                    'preference_versions': after['memories']['versions'],
                    'current_revision': after['current']['revision'],
                    'history_revisions': [row['revision'] for row in after['revisions']],
                    'saved_quality': after['trips'][0]['quality'], 'old_cursor_valid_after_restart': True})
                call(users[1], 'POST', '/api/auth/logout', 204)
            finally:
                # Redis cleanup is exact; shared login IP counters are never reset.
                try:
                    # This entire DB was created by this invocation. Discover
                    # records after a lost/interrupted register/login response;
                    # relying only on completed HTTP bookkeeping could miss keys.
                    with engine.connect() as connection:
                        for session_digest, user_id in connection.execute(select(AuthSession.session_digest, AuthSession.user_id)):
                            owned_keys.add(prefix+'session:'+session_digest)
                            owned_keys.add(prefix+'ratelimit:protected-user:'+hashlib.sha256(str(user_id).encode()).hexdigest())
                        for username in connection.scalars(select(User.username_normalized)):
                            owned_keys.add(prefix+'ratelimit:login-user:'+hashlib.sha256(username.encode()).hexdigest())
                    for user in users:
                        if 'digest' in user:
                            owned_keys.add(prefix+'session:'+user['digest'])
                    if owned_keys:
                        redis.delete(*owned_keys)
                    evidence['redis_owned_keys_cleaned'] = not any(redis.exists(key) for key in owned_keys)
                    evidence['owned_redis_keys'] = sorted(owned_keys)
                finally:
                    stop_local()
                    if changed_compose:
                        compose('up', '-d', '--no-deps', '--wait', 'backend')
                        evidence['normal_compose_restored_before_db_drop'] = True
                        changed_compose = False
                    if override is not None:
                        override.unlink(missing_ok=True)
        evidence['created_databases'], evidence['cleaned_databases'] = CREATED, CLEANED
        evidence['database_cleanup_complete'] = sorted(CREATED) == sorted(CLEANED)
    finally:
        stop_local()
        if log is not None:
            log.close()
        redis.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--evidence', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--start-local', action='store_true')
    mode.add_argument('--compose', action='store_true')
    parser.add_argument('--inject-failure-after-login', action='store_true',
                        help='Negative control: fail after real login, before bookkeeping; expect exit 1 with cleanup')
    args = parser.parse_args()
    evidence = {'scope': 'P0-04 FIXTURE HTTP/read-only history, real PG/Redis, no planner write API',
        'base_url': args.base_url, 'observations': [], 'shared_ip_counters': 'retained with normal TTL',
        'redis_owned_keys_cleaned': False, 'deliberate_failure_control': args.inject_failure_after_login}
    exit_code = 0
    try:
        verify(args, evidence)
    except Exception as error:
        evidence.update(result='FAIL', error_type=type(error).__name__)
        exit_code = 1
    finally:
        evidence['created_databases'], evidence['cleaned_databases'] = CREATED, CLEANED
        evidence['database_cleanup_complete'] = sorted(CREATED) == sorted(CLEANED)
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(json.dumps(evidence, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print('Business HTTP smoke: '+evidence['result']+'; evidence: '+str(args.evidence))
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
