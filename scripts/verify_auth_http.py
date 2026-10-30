"""Real auth smoke for local API or Compose Nginx; credentials stay in memory.

Creates only explicitly named FIXTURE accounts, then deletes their exact IDs
and session/user rate keys in finally. Shared IP quotas retain their real TTL.
Never FLUSH Redis, truncate a database, or terminate another process.
"""
import argparse
import hashlib
import http.cookiejar
import json
from pathlib import Path
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'backend'))

from redis import Redis
from sqlalchemy import delete, select
from app.config import load_settings
from app.persistence.database import make_engine, transaction
from app.persistence.models import User, AuthSession
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError


def run(args):
    settings = load_settings()
    engine = make_engine(settings)
    redis = Redis.from_url(settings.redis_url.get_secret_value(), decode_responses=True)
    evidence = {'scope': 'real HTTP auth fixture; not planning or production acceptance',
        'base_url': args.base_url, 'observations': [], 'created_users': [], 'cleanup_complete': False}
    process, vite, log, keys, owned = None, None, None, set(), []
    prefix = f'tm:{settings.app_env}:'

    def start_local():
        nonlocal process, log
        if log is None:
            (ROOT/'.local').mkdir(exist_ok=True)
            log = (ROOT/'.local/p003-local-server.txt').open('w', encoding='utf-8')
        process = subprocess.Popen([str(ROOT/'backend/.venv/Scripts/python.exe'), '-m', 'app.serve'],
            cwd=ROOT/'backend', stdout=log, stderr=log,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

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
        end = time.monotonic()+30
        while time.monotonic() < end:
            try:
                with urllib.request.urlopen(args.base_url+'/api/health/ready', timeout=3) as r:
                    if r.status == 200:
                        return
            except (urllib.error.URLError, TimeoutError):
                pass
            if process is not None and process.poll() is not None:
                raise RuntimeError('Local API failed to start; see ignored local server log')
            time.sleep(0.2)
        raise RuntimeError('API readiness deadline exceeded')

    def restart():
        if args.start_local:
            before = process.pid
            stop_local()
            start_local()
            after = process.pid
        elif args.restart_compose:
            command = ['docker', 'inspect', '--format', '{{.State.Pid}}', 'travel-maker-backend']
            before = int(subprocess.check_output(command, cwd=ROOT, text=True).strip())
            r = subprocess.run(['docker', 'compose', '--profile', 'full', 'restart', 'backend'],
                cwd=ROOT, capture_output=True)
            if r.returncode:
                raise RuntimeError('Compose backend restart failed')
            after = int(subprocess.check_output(command, cwd=ROOT, text=True).strip())
        else:
            return False
        wait_ready()
        if before == after:
            raise RuntimeError('API process ID must change on restart')
        evidence.setdefault('api_restarts', []).append({'before_pid': before, 'after_pid': after, 'changed': True})
        return True

    def client():
        jar = http.cookiejar.CookieJar()
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)), jar

    def request(opener, path, status, payload=None, headers=None, method=None, label=None):
        data = json.dumps(payload).encode() if payload is not None else None
        request_headers = {'Origin': args.origin, 'Content-Type': 'application/json', 'X-Travel-Client': 'web', **(headers or {})}
        req = urllib.request.Request(args.base_url+path, data=data, headers=request_headers,
            method=method or ('POST' if data is not None else 'GET'))
        try:
            response = opener.open(req, timeout=10)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            body = response.read()
            evidence['observations'].append({'operation': label or path, 'expected': status, 'actual': response.status})
            if response.status != status:
                raise RuntimeError(f'{label or path}: unexpected HTTP {response.status}')
            if path.startswith(('/api/auth/', '/api/me')) and response.headers.get('Cache-Control') != 'no-store':
                raise RuntimeError('Sensitive response must be no-store')
            return json.loads(body) if body else None, response.headers

    def remember_cookie(jar):
        value = next(cookie.value for cookie in jar if cookie.name == 'tm_session')
        session_digest = hashlib.sha256(value.encode()).hexdigest()
        key = prefix+'session:'+session_digest
        keys.add(key)
        return value, key

    try:
        if args.start_local:
            # Refuse a pre-existing listener rather than taking over its process.
            import socket
            from urllib.parse import urlsplit
            target = urlsplit(args.base_url)
            with socket.socket() as sock:
                if sock.connect_ex(('127.0.0.1', target.port or 80)) == 0:
                    raise RuntimeError('Local API port is already occupied')
            start_local()
            if args.start_vite:
                vite = subprocess.Popen(['node', str(ROOT/'frontend/node_modules/vite/bin/vite.js'),
                    '--host', '127.0.0.1', '--port', '5173', '--strictPort'], cwd=ROOT/'frontend',
                    stdout=log, stderr=log, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        wait_ready()
        first, jar = client()
        name, password, new_password = 'fixture_p003_'+uuid4().hex[:12], secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        # Claim only this exact generated name; cleanup can recover an ID even
        # when a successful register response is lost in transit.
        owned.append((name, [password, new_password]))
        request(first, '/api/me', 401, label='initial unauthenticated')
        user, _ = request(first, '/api/auth/register', 201, {'username': name, 'password': password})
        user_id = UUID(user['user_id'])
        evidence['created_users'].append(str(user_id))
        if list(jar):
            raise RuntimeError('Registration must not log in')
        signed, response_headers = request(first, '/api/auth/login', 200, {'username': name.upper(), 'password': password})
        csrf = signed['csrf_token']
        cookie, key = remember_cookie(jar)
        attrs = response_headers['Set-Cookie'].lower()
        if not ('httponly' in attrs and 'path=/' in attrs and 'samesite=lax' in attrs and 'domain=' not in attrs):
            raise RuntimeError('Session cookie attributes mismatch')
        request(first, '/api/me', 200)
        second, second_jar = client()
        request(second, '/api/auth/login', 200, {'username': name, 'password': password})
        remember_cookie(second_jar)
        if restart():
            request(first, '/api/me', 200, label='valid session survives actual API restart')
        request(first, '/api/me/password', 403, {'old_password': password, 'new_password': new_password})
        request(first, '/api/me/password', 204, {'old_password': password, 'new_password': new_password}, {'X-CSRF-Token': csrf})
        request(first, '/api/me', 401, headers={'Cookie': 'tm_session='+cookie}, label='current old cookie invalid after change')
        request(second, '/api/me', 401, label='other old session invalid after change')
        signed, _ = request(first, '/api/auth/login', 200, {'username': name, 'password': new_password})
        cookie, key = remember_cookie(jar)
        old_snapshot = redis.get(key)
        if old_snapshot is None:
            raise RuntimeError('Actual Redis session missing')
        request(first, '/api/auth/logout', 204, headers={'X-CSRF-Token': signed['csrf_token']}, method='POST')
        redis.set(key, old_snapshot, ex=60)
        request(first, '/api/me', 401, headers={'Cookie': 'tm_session='+cookie}, label='restored Redis snapshot rejected')
        if restart():
            request(first, '/api/me', 401, headers={'Cookie': 'tm_session='+cookie}, label='durable revocation survives actual API restart')
        with transaction(engine) as session:
            meta = session.get(AuthSession, hashlib.sha256(cookie.encode()).hexdigest())
            if meta is None or meta.revoked_at is None:
                raise RuntimeError('Durable logout revocation missing')
        # Changing XFF/X-Real-IP cannot create the attacker's IP bucket.
        request(first, '/api/auth/login', 401, {'username': name, 'password': password},
            {'X-Forwarded-For': '203.0.113.253', 'X-Real-IP': '203.0.113.253'}, label='spoofed forwarding headers do not authenticate')
        spoof_key = prefix+'ratelimit:login-ip:'+hashlib.sha256(b'203.0.113.253').hexdigest()
        if redis.exists(spoof_key):
            raise RuntimeError('Untrusted forwarded IP was used')
        keys.add(prefix+'ratelimit:login-user:'+hashlib.sha256(name.encode()).hexdigest())
        keys.add(prefix+'ratelimit:protected-user:'+hashlib.sha256(str(user_id).encode()).hexdigest())
        evidence['result'] = 'PASS'
    except Exception:
        evidence['result'] = 'FAIL'
        raise
    finally:
        try:
            # Discover only sessions of the exact generated fixture usernames.
            with transaction(engine) as session:
                for name, known_passwords in owned:
                    assert name.startswith('fixture_p003_')
                    user = session.scalar(select(User).where(User.username_normalized == name))
                    if user is not None:
                        # Prove ownership even if the register response was lost.
                        ours = False
                        for secret in known_passwords:
                            try:
                                ours = PasswordHasher().verify(user.password_hash, secret)
                            except (VerificationError, InvalidHashError):
                                pass
                            if ours:
                                break
                        if not ours:
                            raise RuntimeError('Refusing to delete an unproven fixture account')
                        for meta in session.scalars(select(AuthSession).where(AuthSession.user_id == user.user_id)):
                            keys.add(prefix+'session:'+meta.session_digest)
                        keys.add(prefix+'ratelimit:login-user:'+hashlib.sha256(name.encode()).hexdigest())
                        keys.add(prefix+'ratelimit:protected-user:'+hashlib.sha256(str(user.user_id).encode()).hexdigest())
                        session.execute(delete(AuthSession).where(AuthSession.user_id == user.user_id))
                        session.delete(user)
            if keys:
                redis.delete(*keys)
            evidence['cleanup_complete'] = not any(redis.exists(key) for key in keys)
            evidence['deleted_owned_redis_keys'] = len(keys)
            evidence['shared_ip_rate_counters'] = 'retained until their normal TTL; never reset shared quotas'
        finally:
            if not evidence['cleanup_complete']:
                evidence['result'] = 'FAIL'
            stop_local()
            if vite is not None:
                vite.terminate()
                vite.wait(timeout=10)
            if log is not None:
                log.close()
            engine.dispose()
            redis.close()
            args.evidence.parent.mkdir(parents=True, exist_ok=True)
            args.evidence.write_text(json.dumps(evidence, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--start-local', action='store_true')
    group.add_argument('--restart-compose', action='store_true')
    parser.add_argument('--start-vite', action='store_true', help='With --start-local, also start the unchanged Vite proxy on 5173')
    args = parser.parse_args()
    if args.start_vite and not args.start_local:
        parser.error('--start-vite requires --start-local')
    try:
        run(args)
    except Exception as exc:
        # Do not print driver messages, request bodies or tracebacks.
        print('Auth HTTP smoke: FAIL; '+type(exc).__name__, file=sys.stderr)
        return 1
    print('Auth HTTP smoke: PASS; evidence: '+str(args.evidence))
    return 0


if __name__ == '__main__':
    sys.exit(main())
