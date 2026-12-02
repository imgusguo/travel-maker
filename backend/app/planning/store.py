"""Transactional boundaries for one process owner and one run."""
from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.auth.service import AuthError
from app.execution.contracts import ExecutionRejected
from app.execution.ledger import sha, utcnow
from app.health import ApiError, ErrorBody
from app.persistence.database import PersistenceError, conflict, transaction
from app.persistence.models import (
    ACTIVE, Artifact, Message, PlanningExecutionGuard, Run, RunEvent, TripRevision, Usage, User,
)
from app.persistence.repositories import UserResources, UserScope, request_fingerprint
from app.persistence.types import snapshot
from app.planning.contracts import RunView, UsageView
from app.planning.owner import process_lock

OWNER_LOCK = 734183206071307
TERMINAL = ('SUCCEEDED', 'FAILED', 'CANCELLED')
ERROR_MESSAGES = {
    'CLARIFICATION_REQUIRED': '需要补充或确认旅行条件。',
    'INVALID_MODEL_OUTPUT': '规划结果未通过校验，请调整需求后重试。',
    'BUDGET_EXHAUSTED': '本次运行已用完规划预算。',
    'UPSTREAM_TIMEOUT': '规划服务超时，请重试。',
    'UPSTREAM_ERROR': '规划服务暂时不可用，请重试。',
    'EXECUTION_INTERRUPTED': '规划进程已中断，请重新提交。',
    'AUTH_REQUIRED': '提交规划的会话已失效。',
    'DEPENDENCY_UNAVAILABLE': '规划依赖暂时不可用，请重试。',
}


class PlanningFailure(Exception):
    def __init__(self, code, questions=()):
        super().__init__(code)
        self.code = code
        self.questions = questions


def plain(value):
    return {key: item for key, item in value.items() if key != 'schema_version'} if value else None


class RunStore:
    def __init__(self, auth, reference_clock=None):
        self.auth = auth
        self.owner = uuid4().hex
        self.connection = None
        self.owner_pid = None
        self.process_lock = None
        self.lock_scope = None
        self.claimed = False
        self.reference_clock = reference_clock

    def start(self):
        try:
            self.process_lock, self.lock_scope = process_lock(
                self.auth.settings.planning_lock_dir, self.auth.engine.url.database)
            self.connection = self.auth.engine.connect()
            self.connection.execution_options(isolation_level='AUTOCOMMIT')
            locked, self.owner_pid = self.connection.execute(
                text('SELECT pg_try_advisory_lock(:key), pg_backend_pid()'), {'key': OWNER_LOCK}).one()
            if not locked:
                self.release_locks()
                return False
            with transaction(self.auth.engine) as session:
                session.execute(insert(PlanningExecutionGuard).values(
                    singleton=True, lock_scope=self.lock_scope).on_conflict_do_nothing())
                scope = session.scalar(select(PlanningExecutionGuard.lock_scope))
                if scope != self.lock_scope:
                    raise AuthError('DEPENDENCY_UNAVAILABLE', 503, 2)
            self.claimed = True
            self.reconcile()
        except (AuthError, OSError, ValueError, PersistenceError, SQLAlchemyError):
            self.release_locks()
            return False
        except BaseException:
            self.release_locks()
            raise
        return True

    def release_locks(self):
        try:
            if self.connection is not None:
                try:
                    self.connection.invalidate()
                finally:
                    self.connection.close()
                    self.connection = None
        finally:
            if self.process_lock is not None:
                self.process_lock.close()
                self.process_lock = None
            self.claimed = False

    def stop(self):
        # The service calls this only after joining the worker and closing its transports.
        try:
            if self.claimed:
                with transaction(self.auth.engine) as session:
                    self.owns_execution(session)
                    session.execute(delete(PlanningExecutionGuard).where(
                        PlanningExecutionGuard.lock_scope == self.lock_scope))
        except (AuthError, PersistenceError):
            # Preserve the scope in PG. Only an entrant using the same lock may recover it.
            pass
        finally:
            self.release_locks()

    def owns_execution(self, session):
        if not self.claimed or self.connection is None or self.process_lock is None:
            raise AuthError('DEPENDENCY_UNAVAILABLE', 503, 2)
        owns_lock = session.scalar(text("""
            SELECT EXISTS (SELECT FROM pg_locks
            WHERE locktype='advisory' AND pid=:pid AND granted AND mode='ExclusiveLock'
              AND classid=(:lock_key >> 32)::oid AND objid=(:lock_key & 4294967295)::oid
              AND objsubid=1 AND database=(SELECT oid FROM pg_database WHERE datname=current_database()))
        """), {'pid': self.owner_pid, 'lock_key': OWNER_LOCK})
        if not owns_lock:
            raise AuthError('DEPENDENCY_UNAVAILABLE', 503, 2)

    @contextmanager
    def authorized(self, principal):
        with self.auth.authorized_transaction(principal) as (session, *_):
            yield UserResources(session, principal.scope)

    def submit(self, principal, thread_id, key, body):
        payload = body.model_dump(mode='json', exclude_unset=True)

        def admit(session, user_id):
            self.owns_execution(session)
            # Serialize admission across different users. Replays bypass all new-run gates.
            session.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': OWNER_LOCK + 1})
            if session.scalar(select(Run.run_id).where(Run.user_id == user_id, text(ACTIVE)).limit(1)):
                raise conflict('RUN_CONFLICT')
            queued = select(func.count()).select_from(Run).where(Run.status == 'QUEUED', Run.execution_owner_id == self.owner)
            if session.scalar(queued) >= 8:
                raise AuthError('RATE_LIMITED', 429, 2)
            self.auth.limits.count('generate-user', user_id, 5, 3600)

        with self.authorized(principal) as repo:
            row, replay = repo.record_run_submission(
                thread_id, body.client_message_id, key, request_fingerprint(payload), body.text, payload,
                principal.session_digest, principal.auth_version, execution_owner_id=self.owner, admit=admit,
            )
            return repo.run_acceptance(row), replay

    def view(self, principal, run_id):
        with self.authorized(principal) as repo:
            row = repo.get_run(run_id)
            usage = list(repo.session.scalars(self.usage_query(row).where(Usage.dispatch_kind == 'OUTBOUND')))
            model = [item for item in usage if item.kind == 'model']

            def total(items, field):
                values = [getattr(item, field) for item in items]
                return sum(values) if values and None not in values else None

            cost = total(usage, 'estimated_cost_minor')
            known = any(item.input_tokens is not None or item.output_tokens is not None or
                        item.estimated_cost_minor is not None for item in usage)
            accounting = UsageView(model_calls=len(model), tool_calls=len(usage) - len(model),
                input_tokens=total(model, 'input_tokens'), output_tokens=total(model, 'output_tokens'),
                estimated_cost_minor=cost, accounting_status='KNOWN' if cost is not None else 'PARTIAL' if known else 'UNKNOWN')
            error = plain(row.error_json)
            return RunView(run_id=run_id, thread_id=row.thread_id, kind=row.kind, status=row.status, stage=row.stage,
                requirements_version=row.requirements_version, result=plain(row.result_ref), error=error, usage=accounting,
                created_at=row.created_at, updated_at=row.updated_at)

    @staticmethod
    def usage_query(row):
        return select(Usage).where(Usage.run_id == row.run_id, Usage.user_id == row.user_id)

    def cancel(self, principal, run_id):
        with self.authorized(principal) as repo:
            row = repo.lock_thread_run(run_id)
            if row.status == 'CANCELLED':
                return row.status, 200
            if row.status in TERMINAL:
                raise conflict('CANCEL_TOO_LATE')
            self.owns_execution(repo.session)
            if row.status != 'CANCEL_REQUESTED':
                row.cancel_requested_at = utcnow()
                if row.status == 'QUEUED':
                    self.finish(repo, row, 'CANCELLED', 'run.cancelled', {'cancelled_at': utcnow().isoformat()})
                else:
                    row.status = 'CANCEL_REQUESTED'
            return row.status, 202

    @contextmanager
    def active(self, principal, run_id, *, queued=False):
        with self.authorized(principal) as repo:
            row = repo.lock_thread_run(run_id)
            self.owns_execution(repo.session)
            if row.execution_owner_id != self.owner or row.session_digest != principal.session_digest:
                raise ExecutionRejected('CANCELLED')
            if row.status != ('QUEUED' if queued else 'RUNNING'):
                raise ExecutionRejected('CANCELLED')
            yield repo, row

    def begin(self, principal, run_id):
        with self.active(principal, run_id, queued=True) as (repo, row):
            row.status, row.stage, row.started_at = 'RUNNING', 'NORMALIZING', utcnow()
            repo.append_event(run_id, 'run.started', {'stage': row.stage, 'attempt': row.attempt})
            repo.append_event(run_id, 'stage.changed', {'stage': row.stage})
            message = repo.get_message(row.input_message_id)
            history = repo.recent_messages(row.thread_id, message.sequence)
            return (plain(row.request_json), self.reference_clock() if self.reference_clock else row.created_at,
                    message.message_id, [(x.message_id, x.role, x.content) for x in history], row.requirements_version)

    def stage(self, principal, run_id, stage):
        with self.active(principal, run_id) as (repo, row):
            row.stage = stage
            repo.append_event(run_id, 'stage.changed', {'stage': stage})

    def preferences(self, principal, run_id):
        with self.active(principal, run_id) as (repo, _):
            return {x.key: {'value': x.value, 'version': x.version} for x in repo.read_preferences()['items']
                    if x.confirmed and x.source == 'MANUAL' and x.scope == 'GLOBAL'}

    def save_requirements(self, principal, run_id, requirements, preferences):
        with self.active(principal, run_id) as (repo, row):
            row.requirements_snapshot = snapshot(requirements)
            row.preference_snapshot = snapshot(preferences)
            repo.record_artifact(run_id, 'REQUIREMENTS', run_id, sha(requirements))

    def save_context(self, principal, run_id, context, preferences):
        with self.active(principal, run_id) as (repo, _):
            entry = repo.record_context(run_id, context.model_ref, context.prompt_version, 'p0-07.v1',
                context.message_ids, context.evidence_ids, preferences, context.budget,
                context.input_hash, context.audit)
            repo.record_artifact(run_id, 'CONTEXT_SNAPSHOT', entry.snapshot_id, context.input_hash)

    def provisional_day(self, principal, run_id, index, draft):
        with self.active(principal, run_id) as (repo, _):
            # The day-ready event is itself the durable provisional record.
            event = repo.append_event(run_id, 'day.ready', {'day_index': index, 'provisional': True, 'day': draft})
            event.payload = snapshot({**event.payload, 'artifact_ref': str(event.event_id)})

    def publish(self, principal, run_id, plan, report, references, deadline):
        itinerary, verification = plan.model_dump(mode='json'), report.model_dump(mode='json')
        with self.authorized(principal) as repo:
            row = repo.lock_thread_run(run_id)
            if row.status == 'SUCCEEDED':
                revision = repo._revision_replay(run_id, 'create_draft', None, itinerary, verification, references)
                if revision is None:
                    raise conflict('IDEMPOTENCY_CONFLICT')
                return plain(row.result_ref)
            if (row.status != 'RUNNING' or row.execution_owner_id != self.owner or
                    row.session_digest != principal.session_digest or row.auth_version != principal.auth_version):
                raise ExecutionRejected('CANCELLED')
            self.owns_execution(repo.session)
            if utcnow() >= deadline:
                raise PlanningFailure('UPSTREAM_TIMEOUT')
            if report.structure_status == 'FAIL' or report.fact_status == 'CONFLICT':
                raise PlanningFailure('INVALID_MODEL_OUTPUT')
            repo.require_reference_owners([('EVIDENCE', x, None) for x in references])
            revision, _ = repo.create_trip_revision(row.thread_id, run_id, plan.title, itinerary, verification, references)
            reply = ('已保存杭州行程草稿。请查看体检报告中的待核实事项。'
                     if plan.data_origin == 'REAL' else 'FIXTURE：已保存杭州行程样例草稿。')
            repo.append_assistant_message(run_id, 'final_answer', reply, [
                {'kind': 'TRIP_REVISION', 'id': str(revision.trip_id), 'revision': 1}])
            repo.record_artifact(run_id, 'TRIP_REVISION', revision.revision_id, sha(itinerary))
            repo.record_artifact(run_id, 'VERIFICATION_REPORT', revision.revision_id, sha(verification))
            for evidence_id in references:
                evidence = repo.get_evidence(evidence_id)
                if evidence.run_id != run_id:
                    raise conflict('IDEMPOTENCY_CONFLICT')
                repo.record_artifact(run_id, 'EVIDENCE', evidence_id, sha(evidence.normalized_json))
            repo.append_event(run_id, 'verification.completed', {'report_id': str(report.report_id),
                'structure_status': report.structure_status, 'fact_status': report.fact_status})
            result = {'kind': 'TRIP_DRAFT', 'trip_id': str(revision.trip_id), 'revision': 1, 'proposal_id': None}
            row.result_ref = snapshot(result)
            self.finish(repo, row, 'SUCCEEDED', 'run.completed', {'result': result})
            return result

    def finish(self, repo, row, status, event_type, payload):
        row.status, row.stage, row.finished_at = status, 'FINISHED', utcnow()
        usages = list(repo.session.scalars(self.usage_query(row).order_by(Usage.started_at, Usage.usage_id)))
        recorded = set(repo.session.scalars(select(Artifact.ref_id).where(
            Artifact.run_id == row.run_id, Artifact.user_id == row.user_id, Artifact.kind == 'USAGE')))
        for usage in usages:
            if usage.status == 'PENDING':
                usage.status, usage.finished_at = 'UNKNOWN', utcnow()
                usage.audit_json = snapshot({**usage.audit_json, 'outcome_code': 'EXECUTION_INTERRUPTED'})
            if usage.usage_id not in recorded:
                repo.record_artifact(row.run_id, 'USAGE', usage.usage_id, sha(usage.audit_json))
        if usages:
            row.usage_ref = usages[-1].usage_id
        repo.append_event(row.run_id, event_type, payload)

    def fail(self, run_id, user_id, code, questions=(), *, recovering=False):
        # Finalization must also work when the initiating Session was revoked.
        with transaction(self.auth.engine) as session:
            self.owns_execution(session)
            session.scalar(select(User).where(User.user_id == user_id).with_for_update())
            repo = UserResources(session, UserScope(user_id))
            row = repo.lock_thread_run(run_id)
            if row.status in TERMINAL or (not recovering and row.execution_owner_id != self.owner):
                return
            if recovering and self.reconcile_publication(repo, row):
                return
            if row.status == 'CANCEL_REQUESTED' and not recovering:
                self.finish(repo, row, 'CANCELLED', 'run.cancelled', {'cancelled_at': utcnow().isoformat()})
                return
            message = ERROR_MESSAGES[code]
            error = ApiError(request_id=uuid4(), error=ErrorBody(code=code, message=message, details=[],
                retryable=code in ('UPSTREAM_TIMEOUT', 'UPSTREAM_ERROR', 'EXECUTION_INTERRUPTED', 'DEPENDENCY_UNAVAILABLE')))
            emission = 'clarification' if questions else 'interruption' if recovering else 'failure'
            repo.append_assistant_message(run_id, emission, '\n'.join([message, *questions]))
            row.error_json = snapshot(error.model_dump(mode='json'))
            self.finish(repo, row, 'FAILED', 'run.failed', {'error': error.error.model_dump(mode='json')})

    def reconcile(self):
        with transaction(self.auth.engine) as session:
            old = list(session.execute(select(Run.run_id, Run.user_id).where(text(ACTIVE), Run.execution_owner_id.is_not(None))))
        for run_id, user_id in old:
            self.fail(run_id, user_id, 'EXECUTION_INTERRUPTED', recovering=True)

    def reconcile_publication(self, repo, row):
        revision = repo.session.scalar(select(TripRevision).where(TripRevision.source_run_id == row.run_id,
            TripRevision.user_id == row.user_id, TripRevision.submission_key == 'create_draft', TripRevision.revision == 1))
        if revision is None or row.status != 'RUNNING':
            return False
        reply = repo.session.scalar(select(Message).where(Message.run_id == row.run_id,
            Message.user_id == row.user_id, Message.emission_key == 'final_answer'))
        report = repo.session.scalar(select(Artifact).where(Artifact.run_id == row.run_id,
            Artifact.user_id == row.user_id, Artifact.kind == 'VERIFICATION_REPORT',
            Artifact.ref_id == revision.revision_id))
        if report is None or reply is None or reply.references_json != [
                {'kind': 'TRIP_REVISION', 'id': str(revision.trip_id), 'revision': 1}]:
            return False
        result = {'kind': 'TRIP_DRAFT', 'trip_id': str(revision.trip_id), 'revision': 1, 'proposal_id': None}
        done = repo.session.scalar(select(RunEvent).where(RunEvent.run_id == row.run_id, RunEvent.type == 'run.completed'))
        row.result_ref = snapshot(result)
        if done is None:
            self.finish(repo, row, 'SUCCEEDED', 'run.completed', {'result': result})
        else:
            row.status, row.stage, row.finished_at = 'SUCCEEDED', 'FINISHED', done.timestamp
        return True
