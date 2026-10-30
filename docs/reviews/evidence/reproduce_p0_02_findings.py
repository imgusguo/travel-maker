"""Independent review probes in one disposable PostgreSQL database."""
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier

root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root / 'backend'))
from sqlalchemy import func, select, text
from app.persistence.database import PersistenceError, transaction
from app.persistence.models import Run, TripRevision
from app.persistence.repositories import UserResources
from app.persistence.types import snapshot
from tests.persistence_support import isolated_database, submission, end_fixture_run, CREATED, CLEANED
from tests.test_persistence import graph

result = {'scope': 'independent P0-02 review probes; FIXTURE data only'}
with isolated_database() as engine:
    user, ids = graph(engine)
    barrier = Barrier(2)

    def submit_same_revision():
        pid = None
        try:
            with transaction(engine) as session:
                pid = session.scalar(text('SELECT pg_backend_pid()'))
                # Coordinate only the start, without overriding repository methods.
                barrier.wait(timeout=5)
                revision, replayed = UserResources(session, user.scope).append_trip_revision(
                    ids['trip'], 1, ids['modify'], 'review_same_action',
                    {'data_origin': 'FIXTURE'}, {'data_origin': 'FIXTURE'})
                value = {'pid': pid, 'outcome': 'OK', 'revision_id': str(revision.revision_id),
                         'revision': revision.revision, 'replayed': replayed}
            return value
        except PersistenceError as exc:
            return {'pid': pid, 'outcome': exc.code, 'http_status': exc.http_status}

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit_same_revision) for _ in range(2)]
        result['concurrent_same_action'] = [f.result(timeout=15) for f in futures]
    with transaction(engine) as session:
        revision, replayed = UserResources(session, user.scope).append_trip_revision(
            ids['trip'], 1, ids['modify'], 'review_same_action',
            {'data_origin': 'FIXTURE'}, {'data_origin': 'FIXTURE'})
        result['later_sequential_retry'] = {'outcome': 'OK', 'replayed': replayed,
                                           'revision_id': str(revision.revision_id)}
        result['revision_count'] = session.scalar(select(func.count()).select_from(TripRevision)
                                                 .where(TripRevision.trip_id == ids['trip']))

    with transaction(engine) as session:
        end_fixture_run(session, UserResources(session, user.scope).get_run(ids['modify']))
        unrelated_run = submission(session, user)
        run_id = unrelated_run.run_id
        unrelated_run.status = 'SUCCEEDED'
        unrelated_run.stage = 'FINISHED'
        unrelated_run.finished_at = datetime.now(timezone.utc)
        unrelated_run.result_ref = snapshot({'kind': 'TRIP_DRAFT', 'trip_id': str(ids['trip']),
                                             'revision': 1, 'proposal_id': None})
    with transaction(engine) as session:
        run = UserResources(session, user.scope).get_run(run_id)
        revision = UserResources(session, user.scope).get_trip_revision(ids['trip'], 1)
        result['unrelated_run_result'] = {
            'committed': True, 'status': run.status, 'run_id': str(run.run_id),
            'referenced_revision_source_run_id': str(revision.source_run_id),
            'same_user': run.user_id == revision.user_id,
            'source_run_matches': run.run_id == revision.source_run_id,
        }

result['cleanup_complete'] = sorted(CREATED) == sorted(CLEANED)
result['created_databases'] = CREATED
result['cleaned_databases'] = CLEANED
target = root / '.local/review-p0-02-probes.json'
target.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(result, ensure_ascii=False, indent=2))
