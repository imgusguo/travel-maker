"""Narrow storage operations composed by future authenticated business services.

UserScope is a trusted server-side input, not an authorization system. P0-03
must obtain it from verified authentication; no API accepts it in P0-02.
"""
import hashlib
import json
import unicodedata
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert

from app.persistence.database import PersistenceError, conflict, not_found
from app.persistence.models import (
    Artifact, AuthSession, ContextSnapshot, Evidence, IdempotencyRecord, Memory,
    Message, Proposal, Run, RunEvent, Thread, Trip, TripRevision, Usage,
)
from app.persistence.types import snapshot


@dataclass(frozen=True)
class UserScope:
    user_id: UUID

    def __post_init__(self):
        if not isinstance(self.user_id, UUID):
            raise TypeError("Trusted UUID user scope required")


@dataclass(frozen=True)
class Page:
    items: list
    next_cursor: object | None


def normalize_username(value):
    normalized = unicodedata.normalize("NFKC", value).strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,32}", normalized):
        raise PersistenceError("INVALID_REQUEST", 422, "Invalid normalized username")
    return normalized


def request_fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _limit(value):
    if type(value) is not int or not 1 <= value <= 100:
        raise ValueError("Page limit must be between 1 and 100")
    return value


class UserResources:
    def __init__(self, session, scope: UserScope):
        if not isinstance(scope, UserScope):
            raise TypeError("Trusted server UserScope required")
        self.session, self.scope = session, scope

    def _get(self, model, field, value, lock=False):
        query = select(model).where(field == value, model.user_id == self.scope.user_id)
        if lock:
            query = query.with_for_update()
        item = self.session.scalar(query.execution_options(populate_existing=True))
        if item is None:
            raise not_found()
        return item

    def get_thread(self, thread_id):
        return self._get(Thread, Thread.thread_id, thread_id)

    def get_run(self, run_id):
        return self._get(Run, Run.run_id, run_id)

    def get_trip(self, trip_id, *, lock=False):
        return self._get(Trip, Trip.trip_id, trip_id, lock=lock)

    def get_message(self, message_id):
        return self._get(Message, Message.message_id, message_id)

    def get_proposal(self, proposal_id, *, lock=False):
        return self._get(Proposal, Proposal.proposal_id, proposal_id, lock=lock)

    def get_evidence(self, evidence_id):
        return self._get(Evidence, Evidence.evidence_id, evidence_id)

    def get_usage(self, usage_id):
        return self._get(Usage, Usage.usage_id, usage_id)

    def get_context(self, snapshot_id):
        return self._get(ContextSnapshot, ContextSnapshot.snapshot_id, snapshot_id)

    def get_artifact(self, artifact_id):
        return self._get(Artifact, Artifact.artifact_id, artifact_id)

    def get_session_metadata(self, digest):
        return self._get(AuthSession, AuthSession.session_digest, digest)

    def create_thread(self, title):
        item = Thread(user_id=self.scope.user_id, title=title)
        self.session.add(item)
        self.session.flush()
        return item

    def create_thread_idempotent(self, title, key):
        operation = '/api/threads'
        fingerprint = request_fingerprint({'title': title})
        old = self._lock_idempotency(operation, key, fingerprint)
        if old is not None:
            self.get_thread(old.resource_id)  # Never replay across a missing/foreign resource.
            if old.resource_kind != 'THREAD' or old.response_status != 201:
                raise PersistenceError('DEPENDENCY_UNAVAILABLE', 503, 'Stored response unavailable')
            return {k: v for k, v in old.response_json.items() if k != 'schema_version'}, True
        item = self.create_thread(title)
        response = {'thread_id': str(item.thread_id), 'title': item.title,
                    'created_at': item.created_at.isoformat().replace('+00:00', 'Z')}
        self._remember(operation, key, fingerprint, item.thread_id, 'THREAD', response, status=201)
        self.session.flush()
        return response, False

    def list_threads(self, limit=20, cursor=None):
        return self._history_page(Thread, Thread.thread_id, limit, cursor)

    def list_trips(self, limit=20, cursor=None):
        return self._history_page(Trip, Trip.trip_id, limit, cursor)

    def list_trip_summaries(self, limit=20, cursor=None):
        query = select(Trip.trip_id, Trip.title, Trip.current_revision, Trip.updated_at, Trip.created_at,
            TripRevision.report_json['structure_status'].as_string().label('structure_status'),
            TripRevision.report_json['fact_status'].as_string().label('fact_status'),
            TripRevision.itinerary_json['data_origin'].as_string().label('data_origin')).join(TripRevision,
                (TripRevision.trip_id == Trip.trip_id) & (TripRevision.user_id == Trip.user_id)
                & (TripRevision.revision == Trip.current_revision)).where(Trip.user_id == self.scope.user_id)
        if cursor is not None:
            query = query.where(tuple_(Trip.created_at, Trip.trip_id) < tuple_(*cursor))
        rows = list(self.session.execute(query.order_by(Trip.created_at.desc(), Trip.trip_id.desc()).limit(_limit(limit)+1)).mappings())
        more = len(rows) > limit
        rows = rows[:limit]
        return Page(rows, (rows[-1]['created_at'], rows[-1]['trip_id']) if more else None)

    def current_trip_revision(self, trip_id):
        # One statement snapshot: no head read followed by a different revision read.
        row = self.session.scalar(select(TripRevision).join(Trip,
            (Trip.trip_id == TripRevision.trip_id) & (Trip.user_id == TripRevision.user_id)
            & (Trip.current_revision == TripRevision.revision)).where(
                Trip.trip_id == trip_id, Trip.user_id == self.scope.user_id))
        if row is None:
            raise not_found()
        return row

    def list_revision_summaries(self, trip_id, limit=20, cursor=None):
        self.get_trip(trip_id)
        query = select(TripRevision.revision_id, TripRevision.revision, TripRevision.source_run_id,
            TripRevision.created_at,
            TripRevision.report_json['structure_status'].as_string().label('structure_status'),
            TripRevision.report_json['fact_status'].as_string().label('fact_status'),
            TripRevision.itinerary_json['data_origin'].as_string().label('data_origin')).where(
                TripRevision.trip_id == trip_id, TripRevision.user_id == self.scope.user_id)
        if cursor is not None:
            query = query.where(tuple_(TripRevision.created_at, TripRevision.revision_id) < tuple_(*cursor))
        rows = list(self.session.execute(query.order_by(TripRevision.created_at.desc(), TripRevision.revision_id.desc())
                                        .limit(_limit(limit)+1)).mappings())
        more = len(rows) > limit
        rows = rows[:limit]
        return Page(rows, (rows[-1]['created_at'], rows[-1]['revision_id']) if more else None)

    def require_reference_owners(self, references):
        """Batch validate indirect public references; never serialize foreign IDs.

        Write-time guards remain intact. These reads also reject a reference
        whose target ownership changed later through an administrative write.
        """
        references = list(references)
        evidence = {ref_id for kind, ref_id, _ in references if kind == 'EVIDENCE'}
        proposals = {ref_id for kind, ref_id, _ in references if kind == 'PROPOSAL'}
        revisions = {(ref_id, version) for kind, ref_id, version in references if kind == 'TRIP_REVISION'}
        for model, key, ids in [(Evidence, Evidence.evidence_id, evidence), (Proposal, Proposal.proposal_id, proposals)]:
            if ids and set(self.session.scalars(select(key).where(model.user_id == self.scope.user_id, key.in_(ids)))) != ids:
                raise not_found()
        if revisions:
            found = set(self.session.execute(select(TripRevision.trip_id, TripRevision.revision).where(
                TripRevision.user_id == self.scope.user_id,
                tuple_(TripRevision.trip_id, TripRevision.revision).in_(revisions))))
            if found != revisions:
                raise not_found()

    def _history_page(self, model, key, limit, cursor):
        query = select(model).where(model.user_id == self.scope.user_id)
        if cursor is not None:
            timestamp, resource_id = cursor
            if not isinstance(timestamp, datetime) or timestamp.utcoffset() is None or not isinstance(resource_id, UUID):
                raise ValueError("Aware timestamp and UUID cursor required")
            query = query.where(tuple_(model.created_at, key) < tuple_(timestamp, resource_id))
        items = list(self.session.scalars(query.order_by(model.created_at.desc(), key.desc()).limit(_limit(limit)+1)))
        more = len(items) > limit
        items = items[:limit]
        next_cursor = (items[-1].created_at, getattr(items[-1], key.key)) if more else None
        return Page(items, next_cursor)

    def list_messages(self, thread_id, after_sequence=0, limit=20):
        self.get_thread(thread_id)
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("Invalid sequence cursor")
        items = list(self.session.scalars(select(Message).where(
            Message.user_id == self.scope.user_id, Message.thread_id == thread_id,
            Message.sequence > after_sequence).order_by(Message.sequence).limit(_limit(limit)+1)))
        return Page(items[:limit], items[limit-1].sequence if len(items) > limit else None)

    def record_session_metadata(self, digest, auth_version, absolute_expires_at):
        item = AuthSession(session_digest=digest, user_id=self.scope.user_id,
                           auth_version=auth_version, absolute_expires_at=absolute_expires_at)
        self.session.add(item)
        self.session.flush()
        return item

    def read_preferences(self):
        rows = list(self.session.scalars(select(Memory).where(Memory.user_id == self.scope.user_id).order_by(Memory.key)))
        # Tombstone values are SQL NULL, and never returned as active preferences.
        return {"items": [row for row in rows if row.deleted_at is None],
                "versions": [{"key": row.key, "version": row.version, "deleted": row.deleted_at is not None} for row in rows]}

    def put_preference(self, key, value, expected_version):
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("Invalid expected version")
        values = dict(user_id=self.scope.user_id, key=key, value=value,
                      version=1, scope="GLOBAL", source="MANUAL", confirmed=True)
        statement = insert(Memory).values(**values)
        if expected_version == 0:
            statement = statement.on_conflict_do_nothing(index_elements=[Memory.user_id, Memory.key, Memory.scope])
        else:
            # An absent row must not be created with a stale positive version.
            statement = update(Memory).where(Memory.user_id == self.scope.user_id, Memory.key == key,
                Memory.scope == "GLOBAL", Memory.version == expected_version).values(
                    value=value, version=Memory.version+1, deleted_at=None, updated_at=func.now(), source="MANUAL", confirmed=True)
        item = self.session.scalar(statement.returning(Memory).execution_options(populate_existing=True))
        if item is None:
            raise conflict("PREFERENCE_CONFLICT")
        return item

    def delete_preference(self, key, expected_version):
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("Invalid expected version")
        row = self.session.scalar(select(Memory).where(Memory.user_id == self.scope.user_id, Memory.key == key).with_for_update().execution_options(populate_existing=True))
        if row is None:
            raise not_found()
        if row.deleted_at is not None and expected_version in (row.version, row.version-1):
            return
        if row.deleted_at is not None or row.version != expected_version:
            raise conflict("PREFERENCE_CONFLICT")
        row.value, row.deleted_at, row.version = None, datetime.now(timezone.utc), row.version+1
        self.session.flush()

    def _lock_idempotency(self, operation, key, request_hash):
        # Transaction-scoped lock serializes missing-key races before thread locks.
        digest = hashlib.blake2b(f"{self.scope.user_id}:{operation}:{key}".encode(), digest_size=8).digest()
        self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": int.from_bytes(digest, "big", signed=True)})
        row = self.session.scalar(select(IdempotencyRecord).where(
            IdempotencyRecord.user_id == self.scope.user_id,
            IdempotencyRecord.operation == operation, IdempotencyRecord.idempotency_key == key))
        if row is not None and row.request_hash != request_hash:
            raise conflict("IDEMPOTENCY_CONFLICT")
        # Expiry is a minimum response-cache policy, never permission to create duplicates.
        return row

    def _remember(self, operation, key, request_hash, resource_id, kind, response, status=202):
        self.session.add(IdempotencyRecord(user_id=self.scope.user_id, operation=operation,
            idempotency_key=key, request_hash=request_hash, resource_id=resource_id, resource_kind=kind,
            response_status=status, response_json=snapshot(response), expires_at=datetime.now(timezone.utc)+timedelta(days=7)))

    def record_run_submission(self, thread_id, client_message_id, idempotency_key, request_hash,
                              content, request_payload, session_digest, auth_version,
                              *, kind="GENERATE", target_trip_id=None, base_revision=None,
                              execution_owner_id=None, admit=None):
        # This only records the accepted unit. No authentication, queue or execution.
        if request_payload.get("text") != content or request_hash != request_fingerprint(request_payload):
            raise PersistenceError("INVALID_REQUEST", 422, "Request fingerprint does not match its validated payload")
        self.get_thread(thread_id)
        operation = f"/api/threads/{thread_id}/runs"
        existing = self._lock_idempotency(operation, idempotency_key, request_hash)
        if existing is not None:
            return self.get_run(existing.resource_id), True
        self._get(Thread, Thread.thread_id, thread_id, lock=True)
        existing_message = self.session.scalar(select(Message).where(
            Message.user_id == self.scope.user_id, Message.thread_id == thread_id,
            Message.client_message_id == client_message_id))
        if existing_message is not None:
            if existing_message.request_hash != request_hash or existing_message.run_id is None:
                raise conflict("IDEMPOTENCY_CONFLICT")
            row = self.get_run(existing_message.run_id)
            self._remember(operation, idempotency_key, request_hash, row.run_id, "RUN", self.run_acceptance(row))
            return row, True
        if admit is not None:
            admit(self.session, self.scope.user_id)
        sequence, version = self.session.execute(update(Thread).where(
            Thread.thread_id == thread_id, Thread.user_id == self.scope.user_id).values(
                next_message_sequence=Thread.next_message_sequence+1,
                requirements_version=Thread.requirements_version+1).returning(
                    Thread.next_message_sequence, Thread.requirements_version)).one()
        run_id, message_id = uuid4(), uuid4()
        row = Run(run_id=run_id, user_id=self.scope.user_id, thread_id=thread_id, kind=kind,
                  requirements_version=version, request_json=snapshot(request_payload), input_message_id=message_id,
                  auth_version=auth_version, session_digest=session_digest, target_trip_id=target_trip_id,
                  base_revision=base_revision, execution_owner_id=execution_owner_id)
        self.session.add(row)
        self.session.flush()
        self.session.add(Message(message_id=message_id, user_id=self.scope.user_id,
            thread_id=thread_id, sequence=sequence-1, role="user", content=content,
            client_message_id=client_message_id, request_hash=request_hash, run_id=run_id))
        self._remember(operation, idempotency_key, request_hash, run_id, "RUN", self.run_acceptance(row))
        self.session.flush()
        return row, False

    @staticmethod
    def run_acceptance(row):
        return {'run_id': str(row.run_id), 'thread_id': str(row.thread_id), 'status': 'QUEUED',
                'message_id': str(row.input_message_id), 'status_url': f'/api/runs/{row.run_id}'}

    def lock_thread_run(self, run_id):
        run = self.get_run(run_id)
        self._get(Thread, Thread.thread_id, run.thread_id, lock=True)
        return self.session.scalar(select(Run).where(Run.run_id == run_id, Run.user_id == self.scope.user_id)
                                   .with_for_update().execution_options(populate_existing=True))

    def append_assistant_message(self, run_id, emission_key, content, references=None):
        run = self.get_run(run_id)
        self._get(Thread, Thread.thread_id, run.thread_id, lock=True)
        old = self.session.scalar(select(Message).where(Message.user_id == self.scope.user_id,
            Message.run_id == run_id, Message.emission_key == emission_key))
        references = [] if references is None else references
        if old is not None:
            if old.content != content or old.references_json != references:
                raise conflict("IDEMPOTENCY_CONFLICT")
            return old, True
        sequence = self.session.scalar(update(Thread).where(Thread.thread_id == run.thread_id,
            Thread.user_id == self.scope.user_id).values(next_message_sequence=Thread.next_message_sequence+1).returning(Thread.next_message_sequence))
        row = Message(user_id=self.scope.user_id, thread_id=run.thread_id, sequence=sequence-1,
                      role="assistant", content=content, run_id=run_id, emission_key=emission_key, references_json=references)
        self.session.add(row)
        self.session.flush()
        return row, False

    def append_event(self, run_id, event_type, payload):
        self.get_run(run_id)
        sequence = self.session.scalar(update(Run).where(Run.run_id == run_id,
            Run.user_id == self.scope.user_id).values(next_event_sequence=Run.next_event_sequence+1).returning(Run.next_event_sequence))
        row = RunEvent(user_id=self.scope.user_id, run_id=run_id, sequence=sequence-1, type=event_type, payload=snapshot(payload))
        self.session.add(row)
        self.session.flush()
        return row

    def _revision_replay(self, run_id, action, trip_id, itinerary, report, evidence_ids):
        self.get_run(run_id)
        row = self.session.scalar(select(TripRevision).where(TripRevision.user_id == self.scope.user_id,
            TripRevision.source_run_id == run_id, TripRevision.submission_key == action))
        if row is not None and (row.itinerary_json != snapshot(itinerary) or row.report_json != snapshot(report)
                               or row.evidence_ids != evidence_ids or (trip_id is not None and row.trip_id != trip_id)):
            raise conflict("IDEMPOTENCY_CONFLICT")
        return row

    def create_trip_revision(self, thread_id, run_id, title, itinerary, report, evidence_ids=None, action="create_draft"):
        self.get_thread(thread_id)
        run = self.get_run(run_id)
        if run.thread_id != thread_id:
            raise PersistenceError("INVALID_REQUEST", 422, "Initial revision must use its origin thread")
        evidence_ids = [] if evidence_ids is None else evidence_ids
        old = self._revision_replay(run_id, action, None, itinerary, report, evidence_ids)
        if old is not None:
            return old, True
        trip = Trip(user_id=self.scope.user_id, origin_thread_id=thread_id, title=title, current_revision=1)
        self.session.add(trip)
        self.session.flush()
        revision = TripRevision(user_id=self.scope.user_id, trip_id=trip.trip_id, revision=1,
            source_run_id=run_id, submission_key=action, itinerary_json=snapshot(itinerary), report_json=snapshot(report), evidence_ids=evidence_ids)
        self.session.add(revision)
        self.session.flush()
        return revision, False

    def append_trip_revision(self, trip_id, expected_revision, run_id, action, itinerary, report, evidence_ids=None):
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("Invalid expected revision")
        self.get_trip(trip_id)
        evidence_ids = [] if evidence_ids is None else evidence_ids
        old = self._revision_replay(run_id, action, trip_id, itinerary, report, evidence_ids)
        if old is not None:
            return old, True
        new_revision = self.session.scalar(update(Trip).where(Trip.trip_id == trip_id,
            Trip.user_id == self.scope.user_id, Trip.current_revision == expected_revision).values(
                current_revision=Trip.current_revision+1).returning(Trip.current_revision))
        if new_revision is None:
            # READ COMMITTED rechecks the CAS predicate after waiting for a
            # concurrent writer. Its commit may be this very action, so reconcile
            # against a fresh statement snapshot before reporting a stale head.
            old = self._revision_replay(run_id, action, trip_id, itinerary, report, evidence_ids)
            if old is not None:
                return old, True
            raise conflict("REVISION_CONFLICT")
        row = TripRevision(user_id=self.scope.user_id, trip_id=trip_id, revision=new_revision,
            source_run_id=run_id, submission_key=action, itinerary_json=snapshot(itinerary), report_json=snapshot(report), evidence_ids=evidence_ids)
        self.session.add(row)
        self.session.flush()
        return row, False

    def get_trip_revision(self, trip_id, revision):
        self.get_trip(trip_id)
        row = self.session.scalar(select(TripRevision).where(TripRevision.trip_id == trip_id,
            TripRevision.user_id == self.scope.user_id, TripRevision.revision == revision))
        if row is None:
            raise not_found()
        return row

    def record_proposal(self, run_id, trip_id, base_revision, content_hash, itinerary, report, diff, impact_days, expires_at):
        self.get_run(run_id)
        self.get_trip_revision(trip_id, base_revision)
        row = Proposal(user_id=self.scope.user_id, source_run_id=run_id, trip_id=trip_id,
            base_revision=base_revision, content_hash=content_hash, itinerary_json=snapshot(itinerary),
            report_json=snapshot(report), diff_json=snapshot(diff), impact_days=impact_days, expires_at=expires_at)
        self.session.add(row)
        self.session.flush()
        return row

    def proposal_for_run(self, run_id):
        return self.session.scalar(select(Proposal).where(Proposal.user_id == self.scope.user_id,
            Proposal.source_run_id == run_id, Proposal.creation_key == "create_proposal"))

    def evidence_rows(self, ids):
        return list(self.session.scalars(select(Evidence).where(
            Evidence.user_id == self.scope.user_id, Evidence.evidence_id.in_(ids))))

    def record_evidence(self, run_id, kind, provider, observed_at, expires_at, data_origin, normalized, source_url=None, raw_excerpt=None):
        self.get_run(run_id)
        row = Evidence(user_id=self.scope.user_id, run_id=run_id, kind=kind, provider=provider,
            observed_at=observed_at, expires_at=expires_at, data_origin=data_origin,
            normalized_json=snapshot(normalized), source_url=source_url, raw_excerpt=raw_excerpt)
        self.session.add(row)
        self.session.flush()
        return row

    def record_usage(self, run_id, invocation_id, kind, provider, status, attempt, started_at,
                     input_tokens=None, output_tokens=None, estimated_cost_minor=None, model=None, pricing_version=None, finished_at=None):
        self.get_run(run_id)
        row = Usage(user_id=self.scope.user_id, run_id=run_id, invocation_id=invocation_id, kind=kind,
            provider=provider, status=status, attempt=attempt, started_at=started_at,
            input_tokens=input_tokens, output_tokens=output_tokens, estimated_cost_minor=estimated_cost_minor,
            model=model, pricing_version=pricing_version, finished_at=finished_at)
        self.session.add(row)
        self.session.flush()
        return row

    def recent_messages(self, thread_id, before_sequence, limit=8):
        self.get_thread(thread_id)
        return list(self.session.scalars(select(Message).where(Message.user_id == self.scope.user_id,
            Message.thread_id == thread_id, Message.sequence < before_sequence)
            .order_by(Message.sequence.desc()).limit(limit)))

    def record_context(self, run_id, model_ref, prompt_version, policy_version, message_ids, evidence_ids,
                       preferences, token_budget, input_hash, redacted_input):
        run = self.get_run(run_id)
        row = ContextSnapshot(user_id=self.scope.user_id, run_id=run_id, requirements_version=run.requirements_version,
            model_ref=model_ref, prompt_version=prompt_version, policy_version=policy_version,
            message_ids=message_ids, evidence_ids=evidence_ids, preference_snapshot=snapshot(preferences),
            token_budget=token_budget, input_hash=input_hash, redacted_input_json=snapshot(redacted_input))
        self.session.add(row)
        self.session.flush()
        return row

    def record_artifact(self, run_id, kind, ref_id, content_hash):
        self.get_run(run_id)
        row = Artifact(user_id=self.scope.user_id, run_id=run_id, kind=kind, ref_id=ref_id, content_hash=content_hash)
        self.session.add(row)
        self.session.flush()
        return row
