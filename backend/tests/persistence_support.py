"""Explicit FIXTURE factories and isolated databases; never authenticate a user."""
import hashlib
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.config import ROOT, load_settings
from app.persistence.database import make_engine, transaction
from app.persistence.models import User, Run
from app.persistence.repositories import UserResources, UserScope, normalize_username, request_fingerprint
from app.persistence.types import snapshot

MIGRATIONS = []
CREATED = []
CLEANED = []


@contextmanager
def isolated_database(incremental=False, before_upgrade=None):
    settings = load_settings()
    source = make_url(settings.database_url.get_secret_value())
    if source.database != "travel_maker" or source.username != "travel_maker":
        raise RuntimeError("Persistence tests require the isolated travel_maker project configuration")
    name = 'tm_p002_test_' + uuid4().hex[:12]
    admin = make_engine(settings).execution_options(isolation_level="AUTOCOMMIT")
    engine = None
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        CREATED.append(name)
        url = source.set(database=name).render_as_string(hide_password=False)
        engine = make_engine(settings.model_copy(update={"database_url": SecretStr(url)}))
        old = os.environ.get("DATABASE_URL")
        try:
            os.environ['DATABASE_URL'] = url
            config = Config(str(ROOT/'backend/alembic.ini'))
            if incremental:
                start = '0001_baseline' if incremental is True else incremental
                command.upgrade(config, start)
                with engine.connect() as connection:
                    assert connection.scalar(text("SELECT version_num FROM alembic_version")) == start
                MIGRATIONS.append({'database':name,'upgrade':start,'result':'PASS'})
                if before_upgrade is not None:
                    before_upgrade(engine)
            command.upgrade(config, 'head')
            command.upgrade(config, 'head')
            with engine.connect() as connection:
                revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
                assert revision == '0005_planning_execution_guard'
            MIGRATIONS.append({'database':name,'upgrade':'head twice','from':start if incremental else 'empty','revision':revision,'result':'PASS'})
        finally:
            if old is None:
                os.environ.pop('DATABASE_URL',None)
            else:
                os.environ['DATABASE_URL'] = old
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if name in CREATED:
            assert re.fullmatch(r'tm_p002_test_[0-9a-f]{12}',name) and name != source.database
            with admin.connect() as connection:
                connection.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
                assert not connection.scalar(text('SELECT 1 FROM pg_database WHERE datname=:name'), {'name':name})
            CLEANED.append(name)
        admin.dispose()


@dataclass(frozen=True)
class Actor:
    user_id: object
    digest: str

    @property
    def scope(self):
        return UserScope(self.user_id)


def actor(session, username=None):
    username = username or 'fixture_' + uuid4().hex[:12]
    row = User(username=username, username_normalized=normalize_username(username), password_hash='FIXTURE_ONLY_NOT_AN_AUTHENTICATION_HASH')
    session.add(row)
    session.flush()
    digest = hashlib.sha256(uuid4().bytes).hexdigest()
    UserResources(session, UserScope(row.user_id)).record_session_metadata(digest,1,datetime.now(timezone.utc)+timedelta(days=7))
    return Actor(row.user_id,digest)


def submission(session, user, thread_id=None, **overrides):
    repo = UserResources(session,user.scope)
    thread_id = thread_id or repo.create_thread('FIXTURE persistence thread').thread_id
    content = overrides.pop('content','FIXTURE input '+uuid4().hex)
    payload = {'text':content}
    values = dict(thread_id=thread_id,client_message_id=uuid4(),idempotency_key=uuid4(),
        request_hash=request_fingerprint(payload),content=content,request_payload=payload,
        session_digest=user.digest,auth_version=1)
    values.update(overrides)
    return repo.record_run_submission(**values)[0]


def end_fixture_run(session, run):
    # Test-only setup; production state transitions belong to P0-07.
    run.status='FAILED'
    run.stage='FINISHED'
    run.finished_at=datetime.now(timezone.utc)
    run.error_json=snapshot({'error':{'code':'EXECUTION_INTERRUPTED','message':'FIXTURE terminal setup','retryable':False,'details':[]},'request_id':str(uuid4())})
    session.flush()
