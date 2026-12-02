"""P0-02 review regressions using real, disposable PostgreSQL databases only."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from queue import Queue
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from app.persistence.database import PersistenceError, transaction
from app.persistence.models import Run, RunEvent, Thread, TripRevision
from app.persistence.repositories import UserResources
from app.persistence.types import snapshot
from tests.conftest import RACES, REFERENCE_RESULTS
from tests.persistence_support import isolated_database, submission, end_fixture_run
from tests.test_persistence import graph


def revision_race(engine, user, trip_id, operations, name):
    """Hold a real row lock until BOTH unchanged repositories reach their CAS.

    pg_stat_activity proves both initial replay queries have already returned
    empty. This forces the reviewed timing window without patching methods/SQL.
    """
    ready, pids = Barrier(3), Queue()

    def execute(operation):
        pid = None
        try:
            with transaction(engine) as session:
                session.execute(text("SET LOCAL statement_timeout = '10s'"))
                pid = session.scalar(text('SELECT pg_backend_pid()'))
                pids.put(pid)
                ready.wait(timeout=5)
                row, replayed = operation(UserResources(session, user.scope))
                value = {'revision_id': str(row.revision_id), 'revision': row.revision,
                         'replayed': replayed, 'itinerary': row.itinerary_json}
            return {'pid': pid, 'result': 'OK', 'value': value}
        except PersistenceError as exc:
            return {'pid': pid, 'result': exc.code, 'http_status': exc.http_status}

    with ThreadPoolExecutor(max_workers=2) as pool:
        # Leave the pool outside the gate transaction: release locks on failure
        # before joining workers, so cleanup does not depend on a timeout.
        with transaction(engine) as gate:
            gate_pid = gate.scalar(text('SELECT pg_backend_pid()'))
            gate.execute(text('SELECT trip_id FROM trips WHERE trip_id=:trip FOR UPDATE'), {'trip': trip_id})
            futures = [pool.submit(execute, operation) for operation in operations]
            ready.wait(timeout=5)
            worker_pids = [pids.get(timeout=5) for _ in operations]
            assert len({gate_pid, *worker_pids}) == 3
            deadline = monotonic() + 5
            with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as observer:
                while True:
                    waiting = observer.execute(text('''
                        SELECT pid, wait_event_type, query FROM pg_stat_activity
                        WHERE pid IN (:first, :second)
                    '''), dict(first=worker_pids[0], second=worker_pids[1])).mappings().all()
                    if len(waiting) == 2 and all(row['wait_event_type'] == 'Lock'
                            and row['query'].lstrip().startswith('UPDATE trips SET') for row in waiting):
                        break
                    assert monotonic() < deadline, 'Both repositories must reach their blocked CAS'
                    sleep(0.01)
        results = [future.result(timeout=15) for future in futures]
    RACES.append({'scenario': name, 'independent_postgresql_connections': True,
                  'gate_pid': gate_pid, 'both_waiting_at_cas': [dict(row) for row in waiting],
                  'results': results})
    return results


@pytest.mark.parametrize('mode', ['same_action_same_content', 'same_action_different_content', 'different_action'])
def test_concurrent_revision_replay_reconciles_after_blocked_cas(persistence_engine, mode):
    user, ids = graph(persistence_engine)
    actions = ['review_commit', 'review_other' if mode == 'different_action' else 'review_commit']
    contents = [{'data_origin': 'FIXTURE', 'variant': i if mode == 'same_action_different_content' else 0} for i in range(2)]
    results = revision_race(persistence_engine, user, ids['trip'], [
        lambda repo, action=action, content=content: repo.append_trip_revision(
            ids['trip'], 1, ids['modify'], action, content, {'data_origin': 'FIXTURE'})
        for action, content in zip(actions, contents)
    ], mode)
    if mode == 'same_action_same_content':
        assert all(row['result'] == 'OK' for row in results)
        assert sorted(row['value']['replayed'] for row in results) == [False, True]
        assert len({row['value']['revision_id'] for row in results}) == 1
    else:
        conflict = 'IDEMPOTENCY_CONFLICT' if mode == 'same_action_different_content' else 'REVISION_CONFLICT'
        assert sorted(row['result'] for row in results) == sorted(['OK', conflict])
        assert next(row for row in results if row['result'] == conflict)['http_status'] == 409
    with transaction(persistence_engine) as session:
        repo = UserResources(session, user.scope)
        assert repo.get_trip(ids['trip']).current_revision == 2
        assert session.scalar(select(func.count()).select_from(TripRevision).where(TripRevision.trip_id == ids['trip'])) == 2
        for index, result in enumerate(results):
            args = (ids['trip'], 1, ids['modify'], actions[index], contents[index], {'data_origin': 'FIXTURE'})
            if result['result'] == 'OK':
                row, replayed = repo.append_trip_revision(*args)
                assert replayed and str(row.revision_id) == result['value']['revision_id']
            else:
                with pytest.raises(PersistenceError) as error:
                    repo.append_trip_revision(*args)
                assert error.value.code == result['result']


def succeed_fixture_run(run, trip_id, revision=1):
    # Storage fixture only: no execution or production transition API.
    run.status, run.stage, run.error_json = 'SUCCEEDED', 'FINISHED', None
    run.finished_at = datetime.now(timezone.utc)
    run.result_ref = snapshot({'kind': 'TRIP_DRAFT', 'trip_id': str(trip_id),
                               'revision': revision, 'proposal_id': None})


def test_own_produced_draft_result_commits_and_reads(persistence_engine):
    user, ids = graph(persistence_engine)
    with transaction(persistence_engine) as session:
        succeed_fixture_run(UserResources(session, user.scope).get_run(ids['run']), ids['trip'])
    with transaction(persistence_engine) as session:
        repo = UserResources(session, user.scope)
        run = repo.get_run(ids['run'])
        revision = repo.get_trip_revision(ids['trip'], run.result_ref['revision'])
        assert run.status == 'SUCCEEDED' and revision.source_run_id == run.run_id
        REFERENCE_RESULTS.append({'scenario': 'own_produced_draft', 'committed': True,
            'run_id': str(run.run_id), 'revision_source_run_id': str(revision.source_run_id),
            'status': run.status, 'source_run_matches': revision.source_run_id == run.run_id})


@pytest.mark.parametrize('reference', ['same_user_other_run', 'other_user', 'missing_trip', 'missing_revision'])
def test_invalid_draft_source_rejected_at_commit_and_whole_transaction_rolls_back(persistence_engine, reference):
    user, ids = graph(persistence_engine)
    other, other_ids = graph(persistence_engine)
    with transaction(persistence_engine) as session:
        end_fixture_run(session, UserResources(session, user.scope).get_run(ids['modify']))
        current = submission(session, user)
        run_id, thread_id = current.run_id, current.thread_id
    event_id, new_thread_id = None, None
    with pytest.raises(PersistenceError) as error:
        with transaction(persistence_engine) as session:
            repo = UserResources(session, user.scope)
            run = repo.get_run(run_id)
            event_id = repo.append_event(run_id, 'run.completed', {'data_origin': 'FIXTURE'}).event_id
            new_thread_id = repo.create_thread('FIXTURE must roll back').thread_id
            target = other_ids['trip'] if reference == 'other_user' else uuid4() if reference == 'missing_trip' else ids['trip']
            succeed_fixture_run(run, target, 99 if reference == 'missing_revision' else 1)
            session.flush()  # Deferred reference guard must fail at COMMIT, not just flush.
    assert (error.value.code, error.value.http_status, str(error.value)) == ('NOT_FOUND', 404, 'Resource not found')
    assert error.value.constraint == 'fk_reference_owner'
    with transaction(persistence_engine) as session:
        run = UserResources(session, user.scope).get_run(run_id)
        assert (run.status, run.stage, run.result_ref, run.finished_at, run.next_event_sequence) == ('QUEUED', 'ACCEPTED', None, None, 1)
        assert run.thread_id == thread_id
        assert session.get(RunEvent, event_id) is None
        assert session.get(Thread, new_thread_id) is None
        REFERENCE_RESULTS.append({'scenario': reference, 'committed': False,
            'run_id': str(run_id), 'result': error.value.code, 'http_status': error.value.http_status,
            'message': str(error.value), 'status_after_rollback': run.status,
            'result_ref_after_rollback': run.result_ref, 'event_rolled_back': True,
            'thread_rolled_back': True, 'event_sequence_after_rollback': run.next_event_sequence})


def test_0002_incremental_upgrade_preserves_data_and_installs_source_guard():
    kept = {}

    def seed_0002(engine):
        user, ids = graph(engine,legacy_usage=True)
        with transaction(engine) as session:
            succeed_fixture_run(UserResources(session, user.scope).get_run(ids['run']), ids['trip'])
            old_sql = session.scalar(text("SELECT pg_get_functiondef('tm_guard_references()'::regprocedure)"))
            draft_sql = old_sql.split("IF NEW.result_ref->>'kind'='TRIP_DRAFT' THEN", 1)[1].split('ELSIF', 1)[0]
            assert 'AND source_run_id=NEW.run_id FOR KEY SHARE' not in draft_sql
        kept.update(user=user, ids=ids)

    with isolated_database(incremental='0002_p0_persistence', before_upgrade=seed_0002) as engine:
        user, ids = kept['user'], kept['ids']
        with transaction(engine) as session:
            repo = UserResources(session, user.scope)
            assert session.scalar(text('SELECT version_num FROM alembic_version')) == '0005_planning_execution_guard'
            assert repo.get_run(ids['run']).status == 'SUCCEEDED'
            assert repo.get_trip_revision(ids['trip'], 1).revision_id == ids['revision']
            sql = session.scalar(text("SELECT pg_get_functiondef('tm_guard_references()'::regprocedure)"))
            draft_sql = sql.split("IF NEW.result_ref->>'kind'='TRIP_DRAFT' THEN", 1)[1].split('ELSIF', 1)[0]
            assert 'AND source_run_id=NEW.run_id FOR KEY SHARE' in draft_sql
            end_fixture_run(session, repo.get_run(ids['modify']))
        with pytest.raises(PersistenceError) as error:
            with transaction(engine) as session:
                current = submission(session, user)
                bad_run_id = current.run_id
                succeed_fixture_run(current, ids['trip'])
        assert error.value.code == 'NOT_FOUND' and error.value.constraint == 'fk_reference_owner'
        with transaction(engine) as session:
            assert session.get(Run, bad_run_id) is None
