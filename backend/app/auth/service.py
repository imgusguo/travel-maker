"""Synchronous service used by FastAPI's thread pool; no credentials in errors.

Every authorization boundary locks users BEFORE auth_sessions. Login rechecks
its verified hash/version under that same user lock. Renewal and revocation
therefore cannot publish a newer authorization version from a stale request.
"""
import json
import logging
import math
import re
import secrets
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import select

from app.auth.limits import Limits
from app.auth.security import Passwords, digest
from app.persistence.database import make_engine, transaction
from app.persistence.models import User, AuthSession
from app.persistence.repositories import UserScope, normalize_username

logger = logging.getLogger(__name__)

REFRESH = """
if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end
redis.call('SET',KEYS[1],ARGV[2],'PX',ARGV[3])
return 1
"""


class AuthError(RuntimeError):
    def __init__(self, code, status, retry_after=None):
        super().__init__(code)
        self.code, self.status, self.retry_after = code, status, retry_after


def unavailable():
    return AuthError('DEPENDENCY_UNAVAILABLE', 503, 2)


def unauthorized():
    return AuthError('AUTH_REQUIRED', 401)


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    auth_version: int
    session_digest: str = field(repr=False)
    username: str
    csrf_token: str = field(repr=False)

    @property
    def scope(self):
        return UserScope(self.user_id)

    def projection(self):
        return dict(user_id=self.user_id, username=self.username, csrf_token=self.csrf_token)


class AuthService:
    def __init__(self, settings, clock=time.time):
        self.settings, self.clock = settings, clock
        self.engine = make_engine(settings)
        self.redis = Redis.from_url(settings.redis_url.get_secret_value(), decode_responses=True,
            socket_connect_timeout=settings.dependency_timeout_seconds,
            socket_timeout=settings.dependency_timeout_seconds, max_connections=30)
        self.passwords = Passwords()
        self.prefix = f'tm:{settings.app_env}:'
        self.limits = Limits(self.redis, self.prefix, self._rate_error)

    def close(self):
        self.redis.close()
        self.engine.dispose()

    @staticmethod
    def _rate_error(seconds):
        raise AuthError('RATE_LIMITED', 429, seconds)

    def session_key(self, session_digest):
        return self.prefix + 'session:' + session_digest

    def register(self, username, password):
        normalized = normalize_username(username)
        encoded = self.passwords.hash(password)
        with transaction(self.engine) as session:
            user = User(username=normalized, username_normalized=normalized, password_hash=encoded)
            session.add(user)
            session.flush()
            result = dict(user_id=user.user_id, username=user.username)
        return result

    def login(self, username, password, ip):
        # Even syntactically invalid names share their normalized failure bucket.
        normalized = unicodedata.normalize('NFKC', username).strip().lower()
        reservation = self.limits.login_start(ip, normalized)
        with transaction(self.engine) as session:
            user = session.scalar(select(User).where(User.username_normalized == normalized))
            user_id = user.user_id if user is not None else None
            encoded = user.password_hash if user is not None else None
            version = user.auth_version if user is not None else None
            active = user is not None and user.status == 'ACTIVE'
        verified = self.passwords.verify(encoded, password)
        valid = verified and active
        self.limits.login_finish(reservation, not valid)
        if not valid:
            raise AuthError('INVALID_CREDENTIALS', 401)
        raw, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        session_digest = digest(raw)
        with transaction(self.engine) as session:
            user = session.scalar(select(User).where(User.user_id == user_id).with_for_update())
            if user is None or user.status != 'ACTIVE' or user.auth_version != version or user.password_hash != encoded:
                raise AuthError('INVALID_CREDENTIALS', 401)
            now = self.clock()
            absolute = now + self.settings.session_absolute_seconds
            session.add(AuthSession(session_digest=session_digest, user_id=user_id, auth_version=version,
                absolute_expires_at=datetime.fromtimestamp(absolute, timezone.utc)))
        data = dict(user_id=str(user_id), auth_version=version, created_at=now, last_seen=now,
                    absolute_expires_at=absolute, csrf_token=csrf)
        try:
            stored = self.redis.set(self.session_key(session_digest), json.dumps(data), px=self._ttl(data, self.clock()))
            if not stored:
                raise RedisError('Session storage unavailable')
        except RedisError:
            # Never issue the cookie even if the failed Redis write was ambiguous.
            with transaction(self.engine) as session:
                session.scalar(select(User).where(User.user_id == user_id).with_for_update())
                meta = session.scalar(select(AuthSession).where(AuthSession.session_digest == session_digest).with_for_update())
                meta.revoked_at = datetime.now(timezone.utc)
            raise unavailable() from None
        # Close PG-commit -> Redis-write races against password changes/revocation.
        principal = Principal(user_id, version, session_digest, normalized, csrf)
        with self.authorized_transaction(principal):
            pass
        return principal, raw

    def _ttl(self, data, now):
        if data['absolute_expires_at'] <= now:
            raise unauthorized()
        return max(1, math.floor(min(data['absolute_expires_at']-now, self.settings.session_idle_seconds)*1000))

    def _read(self, session_digest):
        raw = self.redis.get(self.session_key(session_digest))
        if raw is None:
            raise unauthorized()
        try:
            if len(raw) > 8192:
                raise ValueError()
            data = json.loads(raw)
            if type(data) is not dict or type(data.get('user_id')) is not str:
                raise ValueError()
            UUID(data['user_id'])
            if type(data['auth_version']) is not int or not re.fullmatch(r'[A-Za-z0-9_-]{43}', data['csrf_token']):
                raise ValueError()
            if any(type(data[k]) not in (int, float) or not math.isfinite(data[k])
                   for k in ('created_at', 'last_seen', 'absolute_expires_at')):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise unauthorized() from None
        return raw, data

    @contextmanager
    def authorized_transaction(self, principal):
        """Reusable recheck at a tool/commit boundary; transaction owns row locks.

        A caller composes its future writes in the yielded Session. No run
        executor or already-in-flight external-call cancellation is implemented.
        """
        with transaction(self.engine) as session:
            user = session.scalar(select(User).where(User.user_id == principal.user_id).with_for_update())
            meta = session.scalar(select(AuthSession).where(AuthSession.session_digest == principal.session_digest,
                AuthSession.user_id == principal.user_id).with_for_update())
            now = self.clock()
            if user is None or meta is None or user.status != 'ACTIVE' or meta.revoked_at is not None or (
                meta.absolute_expires_at.timestamp() <= now or user.auth_version != principal.auth_version
                or meta.auth_version != user.auth_version
            ):
                raise unauthorized()
            raw, data = self._read(principal.session_digest)
            if (data['user_id'] != str(user.user_id) or data['auth_version'] != user.auth_version
                or not secrets.compare_digest(data['csrf_token'], principal.csrf_token)
                or abs(data['absolute_expires_at']-meta.absolute_expires_at.timestamp()) > 0.001
                or data['absolute_expires_at'] <= now or data['last_seen'] + self.settings.session_idle_seconds <= now
                or not data['created_at'] <= data['last_seen'] < data['absolute_expires_at']):
                raise unauthorized()
            yield session, user, meta, raw, data

    def authenticate(self, cookie, csrf=None, write=False, *, consume_rate=True, renew=True):
        if cookie is None or not re.fullmatch(r'[A-Za-z0-9_-]{43}', cookie):
            raise unauthorized()
        session_digest = digest(cookie)
        _, data = self._read(session_digest)
        principal = Principal(UUID(data['user_id']), data['auth_version'], session_digest, '', data['csrf_token'])
        with self.authorized_transaction(principal) as (_, user, _, raw, data):
            if write and (csrf is None or not re.fullmatch(r'[A-Za-z0-9_-]{43}', csrf)
                          or not secrets.compare_digest(csrf, data['csrf_token'])):
                raise AuthError('FORBIDDEN', 403)
            if consume_rate:
                self.limits.count('protected-user', user.user_id, 60, 60)
            if renew:
                now = self.clock()
                data['last_seen'] = max(data['last_seen'], now)
                if not self.redis.eval(REFRESH, 1, self.session_key(session_digest), raw, json.dumps(data), self._ttl(data, now)):
                    raise unauthorized()
            return Principal(user.user_id, user.auth_version, session_digest, user.username, data['csrf_token'])

    def logout(self, principal):
        with self.authorized_transaction(principal) as (_, _, meta, _, _):
            meta.revoked_at = datetime.now(timezone.utc)
        try:
            self.redis.delete(self.session_key(principal.session_digest))
        except RedisError:
            logger.warning('Redis cleanup unavailable after durable session revocation')

    def change_password(self, principal, old_password, new_password):
        encoded = self.passwords.hash(new_password)
        with self.authorized_transaction(principal) as (_, user, _, _, _):
            if not self.passwords.verify(user.password_hash, old_password):
                raise AuthError('INVALID_CREDENTIALS', 401)
            user.password_hash, user.auth_version = encoded, user.auth_version+1
        # Version change invalidates ALL old sessions even if their Redis keys persist.
        try:
            self.redis.delete(self.session_key(principal.session_digest))
        except RedisError:
            logger.warning('Redis cleanup unavailable after durable password change')
