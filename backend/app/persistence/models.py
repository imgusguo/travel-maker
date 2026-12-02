"""P0 tables. Resource ownership is enforced by composite foreign keys.

Deferred FKs allow run/message and trip/current-revision cycles inside one
transaction, but prohibit incomplete graphs at COMMIT. JSON reference checks
and immutable revision guards are installed by the frozen migration.
"""
from uuid import uuid4

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint as CK, Column, ForeignKey,
    ForeignKeyConstraint as FK, Index, Integer, MetaData, String, Text,
    UniqueConstraint as UQ, func, text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase

from app.persistence.types import AwareTimestamp, IntegerAmount, Snapshot


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention={"pk": "pk_%(table_name)s", "ix": "ix_%(column_0_label)s", "fk": "fk_%(table_name)s_%(column_0_name)s"})


class Stamp:
    created_at = Column(AwareTimestamp(), nullable=False, server_default=func.now())
    updated_at = Column(AwareTimestamp(), nullable=False, server_default=func.now(), onupdate=func.now())


class Owned(Stamp):
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=False)


def uid():
    return Column(UUID(as_uuid=True), primary_key=True, default=uuid4)


def identity(table, field):
    return UQ(field, "user_id", name=f"uq_{table}_owner")


def owner_fk(local, target, remote, *, name, deferred=False):
    return FK([local, "user_id"], [f"{target}.{remote}", f"{target}.user_id"],
              name=name, deferrable=deferred, initially="DEFERRED" if deferred else None,
              use_alter=deferred)


def enum(column, values, name):
    return CK(f"{column} IN ({','.join(repr(v) for v in values.split())})", name=name)


def versioned(column, name):
    return CK(f"{column} IS NULL OR tm_snapshot_valid({column})", name=name)


class User(Stamp, Base):
    __tablename__ = "users"
    user_id = uid()
    username = Column(String(128), nullable=False)
    username_normalized = Column(String(32), nullable=False)
    password_hash = Column(Text, nullable=False)
    status = Column(String(16), nullable=False, server_default="ACTIVE")
    auth_version = Column(Integer, nullable=False, server_default="1")
    __table_args__ = (
        UQ("username_normalized", name="uq_users_normalized"),
        CK("username_normalized ~ '^[a-z0-9_]{3,32}$'", name="ck_username_normalized"),
        CK("auth_version >= 1", name="ck_user_auth_version"),
        CK("length(password_hash) > 0", name="ck_password_hash_present"),
        enum("status", "ACTIVE DISABLED", "ck_user_status"),
    )


class AuthSession(Owned, Base):
    __tablename__ = "auth_sessions"
    session_digest = Column(String(64), primary_key=True)
    auth_version = Column(Integer, nullable=False)
    absolute_expires_at = Column(AwareTimestamp(), nullable=False)
    revoked_at = Column(AwareTimestamp())
    __table_args__ = (
        identity(__tablename__, "session_digest"),
        UQ("session_digest", "user_id", "auth_version", name="uq_session_auth_snapshot"),
        CK("session_digest ~ '^[0-9a-f]{64}$'", name="ck_session_digest"),
        CK("auth_version >= 1", name="ck_session_auth_version"),
        CK("absolute_expires_at > created_at", name="ck_session_expiry"),
        CK("revoked_at IS NULL OR revoked_at >= created_at", name="ck_session_revocation"),
    )


class Thread(Owned, Base):
    __tablename__ = "threads"
    thread_id = uid()
    title = Column(String(200), nullable=False)
    next_message_sequence = Column(BigInteger, nullable=False, server_default="1")
    requirements_version = Column(Integer, nullable=False, server_default="0")
    __table_args__ = (
        identity(__tablename__, "thread_id"),
        CK("next_message_sequence >= 1 AND requirements_version >= 0", name="ck_thread_counters"),
        Index("ix_threads_page", "user_id", "created_at", "thread_id"),
    )


class Message(Owned, Base):
    __tablename__ = "conversation_messages"
    message_id = uid()
    thread_id = Column(UUID(as_uuid=True), nullable=False)
    sequence = Column(BigInteger, nullable=False)
    role = Column(String(16), nullable=False)
    content = Column(Text, nullable=False)
    status = Column(String(16), nullable=False, server_default="COMPLETED")
    client_message_id = Column(UUID(as_uuid=True))
    request_hash = Column(String(64))
    run_id = Column(UUID(as_uuid=True))
    emission_key = Column(String(100))
    references_json = Column(JSONB, nullable=False, server_default="[]")
    __table_args__ = (
        identity(__tablename__, "message_id"),
        UQ("message_id", "thread_id", "user_id", "run_id", "role", name="uq_message_run_input"),
        UQ("thread_id", "sequence", name="uq_message_sequence"),
        UQ("user_id", "thread_id", "client_message_id", name="uq_message_client"),
        UQ("run_id", "emission_key", name="uq_message_emission"),
        owner_fk("thread_id", "threads", "thread_id", name="fk_message_thread"),
        FK(["run_id", "thread_id", "user_id"], ["runs.run_id", "runs.thread_id", "runs.user_id"],
           name="fk_message_run_thread", deferrable=True, initially="DEFERRED", use_alter=True),
        CK("sequence >= 1 AND length(content) BETWEEN 1 AND 20000", name="ck_message_shape"),
        enum("role", "user assistant", "ck_message_role"),
        enum("status", "PENDING COMPLETED FAILED CANCELLED", "ck_message_status"),
        CK("(role='user' AND client_message_id IS NOT NULL AND request_hash IS NOT NULL AND request_hash ~ '^[0-9a-f]{64}$' AND emission_key IS NULL) OR "
           "(role='assistant' AND client_message_id IS NULL AND request_hash IS NULL AND run_id IS NOT NULL AND emission_key IS NOT NULL AND length(emission_key) > 0)",
           name="ck_message_role_keys"),
        CK("jsonb_typeof(references_json)='array'", name="ck_message_references"),
    )


class Memory(Owned, Base):
    __tablename__ = "user_memories"
    memory_id = uid()
    key = Column(String(40), nullable=False)
    value = Column(JSONB(none_as_null=True))
    version = Column(Integer, nullable=False)
    confirmed = Column(Boolean, nullable=False, server_default=text("true"))
    source = Column(String(32), nullable=False, server_default="MANUAL")
    scope = Column(String(16), nullable=False, server_default="GLOBAL")
    deleted_at = Column(AwareTimestamp())
    __table_args__ = (
        identity(__tablename__, "memory_id"),
        UQ("user_id", "key", "scope", name="uq_memory_key"),
        CK("version >= 1 AND confirmed AND scope='GLOBAL'", name="ck_memory_version_scope"),
        enum("source", "MANUAL EXPLICIT_CONVERSATION", "ck_memory_source"),
        enum("key", "pace max_walk_minutes_per_day dietary_restrictions prefer_indoor", "ck_memory_key"),
        CK("(deleted_at IS NOT NULL AND value IS NULL) OR (deleted_at IS NULL AND value IS NOT NULL AND "
           "((key='pace' AND value IN ('\"RELAXED\"'::jsonb,'\"BALANCED\"'::jsonb,'\"COMPACT\"'::jsonb)) OR "
           "(key='max_walk_minutes_per_day' AND jsonb_typeof(value)='number' AND value::text ~ '^[0-9]+$' AND value::numeric BETWEEN 0 AND 720) OR "
           "(key='prefer_indoor' AND jsonb_typeof(value)='boolean') OR "
           "(key='dietary_restrictions' AND tm_string_set_valid(value))))", name="ck_memory_value"),
    )


class Trip(Owned, Base):
    __tablename__ = "trips"
    trip_id = uid()
    origin_thread_id = Column(UUID(as_uuid=True), nullable=False)
    title = Column(String(200), nullable=False)
    status = Column(String(16), nullable=False, server_default="DRAFT")
    current_revision = Column(Integer, nullable=False)
    __table_args__ = (
        identity(__tablename__, "trip_id"),
        owner_fk("origin_thread_id", "threads", "thread_id", name="fk_trip_thread"),
        FK(["trip_id", "user_id", "current_revision"],
           ["trip_revisions.trip_id", "trip_revisions.user_id", "trip_revisions.revision"],
           name="fk_trip_current_revision", deferrable=True, initially="DEFERRED", use_alter=True),
        CK("current_revision >= 1 AND status='DRAFT'", name="ck_trip_head"),
        Index("ix_trips_page", "user_id", "created_at", "trip_id"),
    )


class TripRevision(Owned, Base):
    __tablename__ = "trip_revisions"
    revision_id = uid()
    trip_id = Column(UUID(as_uuid=True), nullable=False)
    revision = Column(Integer, nullable=False)
    source_run_id = Column(UUID(as_uuid=True), nullable=False)
    submission_key = Column(String(100), nullable=False)
    itinerary_json = Column(Snapshot(), nullable=False)
    report_json = Column(Snapshot(), nullable=False)
    evidence_ids = Column(ARRAY(UUID(as_uuid=True)), nullable=False, server_default="{}")
    __table_args__ = (
        identity(__tablename__, "revision_id"),
        UQ("trip_id", "user_id", "revision", name="uq_revision_owner_number"),
        UQ("trip_id", "revision", name="uq_trip_revision"),
        UQ("source_run_id", "submission_key", name="uq_revision_submission"),
        owner_fk("trip_id", "trips", "trip_id", name="fk_revision_trip"),
        owner_fk("source_run_id", "runs", "run_id", name="fk_revision_run"),
        CK("revision >= 1 AND length(submission_key) > 0", name="ck_revision_shape"),
        versioned("itinerary_json", "ck_revision_itinerary"), versioned("report_json", "ck_revision_report"),
    )


ACTIVE = "status IN ('QUEUED','RUNNING','CANCEL_REQUESTED','WAITING_INPUT')"


class Run(Owned, Base):
    __tablename__ = "runs"
    run_id = uid()
    thread_id = Column(UUID(as_uuid=True), nullable=False)
    kind = Column(String(16), nullable=False)
    status = Column(String(24), nullable=False, server_default="QUEUED")
    stage = Column(String(32), nullable=False, server_default="ACCEPTED")
    requirements_version = Column(Integer, nullable=False)
    request_json = Column(Snapshot(), nullable=False)
    input_message_id = Column(UUID(as_uuid=True), nullable=False)
    input_message_role = Column(String(16), nullable=False, server_default="user")
    requirements_snapshot = Column(Snapshot())
    preference_snapshot = Column(Snapshot())
    target_trip_id = Column(UUID(as_uuid=True))
    base_revision = Column(Integer)
    result_ref = Column(Snapshot())
    error_json = Column(Snapshot())
    usage_ref = Column(UUID(as_uuid=True))
    execution_owner_id = Column(String(100))
    auth_version = Column(Integer, nullable=False)
    session_digest = Column(String(64), nullable=False)
    attempt = Column(Integer, nullable=False, server_default="1")
    next_event_sequence = Column(BigInteger, nullable=False, server_default="1")
    cancel_requested_at = Column(AwareTimestamp())
    started_at = Column(AwareTimestamp())
    finished_at = Column(AwareTimestamp())
    __table_args__ = (
        identity(__tablename__, "run_id"),
        UQ("run_id", "thread_id", "user_id", name="uq_run_thread_owner"),
        UQ("run_id", "user_id", "requirements_version", name="uq_run_requirements"),
        UQ("run_id", "target_trip_id", "user_id", "base_revision", name="uq_run_target_version"),
        owner_fk("thread_id", "threads", "thread_id", name="fk_run_thread"),
        FK(["input_message_id", "thread_id", "user_id", "run_id", "input_message_role"],
           ["conversation_messages.message_id", "conversation_messages.thread_id", "conversation_messages.user_id", "conversation_messages.run_id", "conversation_messages.role"],
           name="fk_run_input_message", deferrable=True, initially="DEFERRED", use_alter=True),
        FK(["session_digest", "user_id", "auth_version"],
           ["auth_sessions.session_digest", "auth_sessions.user_id", "auth_sessions.auth_version"], name="fk_run_session"),
        owner_fk("target_trip_id", "trips", "trip_id", name="fk_run_target_trip"),
        FK(["target_trip_id", "user_id", "base_revision"],
           ["trip_revisions.trip_id", "trip_revisions.user_id", "trip_revisions.revision"], name="fk_run_base_revision", use_alter=True),
        FK(["usage_ref", "run_id", "user_id"], ["usage_records.usage_id", "usage_records.run_id", "usage_records.user_id"],
           name="fk_run_usage", deferrable=True, initially="DEFERRED", use_alter=True),
        CK("requirements_version >= 1 AND auth_version >= 1 AND attempt >= 1 AND next_event_sequence >= 1 AND input_message_role='user'", name="ck_run_counters"),
        CK("(kind='GENERATE' AND target_trip_id IS NULL AND base_revision IS NULL) OR "
           "(kind='MODIFY' AND target_trip_id IS NOT NULL AND base_revision IS NOT NULL AND base_revision >= 1)", name="ck_run_target"),
        enum("kind", "GENERATE MODIFY", "ck_run_kind"),
        enum("status", "QUEUED RUNNING SUCCEEDED FAILED CANCEL_REQUESTED CANCELLED", "ck_run_status_p0"),
        enum("stage", "ACCEPTED NORMALIZING READING_PREFERENCES RESEARCHING GROUNDING BUILDING_CONTEXT PLANNING CHECKING REPAIRING SAVING FINISHED", "ck_run_stage"),
        CK("(status='SUCCEEDED' AND result_ref IS NOT NULL AND error_json IS NULL AND finished_at IS NOT NULL) OR "
           "(status='FAILED' AND result_ref IS NULL AND error_json IS NOT NULL AND finished_at IS NOT NULL) OR "
           "(status='CANCELLED' AND result_ref IS NULL AND finished_at IS NOT NULL) OR "
           "(status IN ('QUEUED','RUNNING','CANCEL_REQUESTED') AND result_ref IS NULL AND error_json IS NULL AND finished_at IS NULL)", name="ck_run_outcome"),
        *(versioned(c, f"ck_run_{c}") for c in ["request_json", "requirements_snapshot", "preference_snapshot", "result_ref", "error_json"]),
        CK("tm_request_safe(request_json)", name="ck_run_no_credentials"),
        Index("uq_run_active_thread", "thread_id", unique=True, postgresql_where=text(ACTIVE)),
        Index("uq_run_active_user", "user_id", unique=True, postgresql_where=text(ACTIVE)),
    )


class RunEvent(Owned, Base):
    __tablename__ = "run_events"
    event_id = uid()
    run_id = Column(UUID(as_uuid=True), nullable=False)
    sequence = Column(BigInteger, nullable=False)
    type = Column(String(40), nullable=False)
    payload = Column(Snapshot(), nullable=False)
    timestamp = Column(AwareTimestamp(), nullable=False, server_default=func.now())
    __table_args__ = (
        identity(__tablename__, "event_id"), UQ("run_id", "sequence", name="uq_event_sequence"),
        owner_fk("run_id", "runs", "run_id", name="fk_event_run"),
        CK("sequence >= 1", name="ck_event_sequence"), versioned("payload", "ck_event_payload"),
        enum("type", "run.started stage.changed day.ready verification.completed proposal.ready run.completed run.failed run.cancelled", "ck_event_type_p0"),
    )


class Proposal(Owned, Base):
    __tablename__ = "change_proposals"
    proposal_id = uid()
    trip_id = Column(UUID(as_uuid=True), nullable=False)
    source_run_id = Column(UUID(as_uuid=True), nullable=False)
    creation_key = Column(String(32), nullable=False, server_default="create_proposal")
    base_revision = Column(Integer, nullable=False)
    content_hash = Column(String(64), nullable=False)
    itinerary_json = Column(Snapshot(), nullable=False)
    report_json = Column(Snapshot(), nullable=False)
    diff_json = Column(Snapshot(), nullable=False)
    impact_days = Column(ARRAY(Integer), nullable=False)
    status = Column(String(16), nullable=False, server_default="READY")
    expires_at = Column(AwareTimestamp(), nullable=False)
    confirmed_revision = Column(Integer)
    __table_args__ = (
        identity(__tablename__, "proposal_id"),
        UQ("source_run_id", "creation_key", name="uq_proposal_action"),
        owner_fk("trip_id", "trips", "trip_id", name="fk_proposal_trip"),
        owner_fk("source_run_id", "runs", "run_id", name="fk_proposal_run"),
        FK(["source_run_id", "trip_id", "user_id", "base_revision"],
           ["runs.run_id", "runs.target_trip_id", "runs.user_id", "runs.base_revision"], name="fk_proposal_run_target"),
        FK(["trip_id", "user_id", "base_revision"], ["trip_revisions.trip_id", "trip_revisions.user_id", "trip_revisions.revision"], name="fk_proposal_base"),
        FK(["trip_id", "user_id", "confirmed_revision"], ["trip_revisions.trip_id", "trip_revisions.user_id", "trip_revisions.revision"], name="fk_proposal_confirmed"),
        CK("base_revision >= 1 AND content_hash ~ '^[0-9a-f]{64}$' AND creation_key='create_proposal'", name="ck_proposal_shape"),
        CK("tm_day_set_valid(impact_days)", name="ck_proposal_days"),
        CK("expires_at > created_at", name="ck_proposal_expiry"),
        CK("(status='CONFIRMED' AND confirmed_revision IS NOT NULL AND confirmed_revision=base_revision+1) OR (status<>'CONFIRMED' AND confirmed_revision IS NULL)", name="ck_proposal_confirmation"),
        enum("status", "READY CONFIRMED EXPIRED REJECTED", "ck_proposal_status"),
        *(versioned(c, f"ck_proposal_{c}") for c in ["itinerary_json", "report_json", "diff_json"]),
    )


class Evidence(Owned, Base):
    __tablename__ = "evidence_items"
    evidence_id = uid()
    run_id = Column(UUID(as_uuid=True), nullable=False)
    kind = Column(String(32), nullable=False)
    provider = Column(String(100), nullable=False)
    source_url = Column(Text)
    observed_at = Column(AwareTimestamp(), nullable=False)
    expires_at = Column(AwareTimestamp())
    data_origin = Column(String(16), nullable=False)
    normalized_json = Column(Snapshot(), nullable=False)
    raw_excerpt = Column(Text)
    __table_args__ = (
        identity(__tablename__, "evidence_id"), owner_fk("run_id", "runs", "run_id", name="fk_evidence_run"),
        CK("expires_at IS NULL OR expires_at > observed_at", name="ck_evidence_expiry"),
        enum("kind", "WEB PLACE ROUTE OPENING WEATHER FIXTURE", "ck_evidence_kind"),
        CK("source_url IS NULL OR source_url ~ '^https://'", name="ck_evidence_source_url"),
        enum("data_origin", "FIXTURE REAL", "ck_evidence_origin"),
        versioned("normalized_json", "ck_evidence_snapshot"),
    )


class Usage(Owned, Base):
    __tablename__ = "usage_records"
    usage_id = uid()
    run_id = Column(UUID(as_uuid=True), nullable=False)
    invocation_id = Column(UUID(as_uuid=True), nullable=False)
    kind = Column(String(32), nullable=False)
    provider = Column(String(100), nullable=False)
    model = Column(String(200))
    status = Column(String(16), nullable=False)
    attempt = Column(Integer, nullable=False)
    input_tokens = Column(BigInteger)
    output_tokens = Column(BigInteger)
    estimated_cost_minor = Column(IntegerAmount())
    pricing_version = Column(String(100))
    started_at = Column(AwareTimestamp(), nullable=False)
    finished_at = Column(AwareTimestamp())
    dispatch_kind = Column(String(16), nullable=False, server_default='LEGACY')
    reserved_input_tokens = Column(BigInteger, nullable=False, server_default='0')
    reserved_output_tokens = Column(BigInteger, nullable=False, server_default='0')
    request_hash = Column(String(64))
    audit_json = Column(Snapshot())
    __table_args__ = (
        identity(__tablename__, "usage_id"),
        UQ("usage_id", "run_id", "user_id", name="uq_usage_run_owner"),
        UQ("invocation_id", "attempt", name="uq_usage_attempt"),
        owner_fk("run_id", "runs", "run_id", name="fk_usage_run"),
        CK("attempt >= 1 AND (input_tokens IS NULL OR input_tokens >= 0) AND (output_tokens IS NULL OR output_tokens >= 0) AND (estimated_cost_minor IS NULL OR estimated_cost_minor >= 0)", name="ck_usage_counts"),
        CK("finished_at IS NULL OR finished_at >= started_at", name="ck_usage_time"),
        enum("status", "PENDING SUCCEEDED FAILED PARTIAL UNKNOWN", "ck_usage_status"),
        enum("dispatch_kind", "LEGACY OUTBOUND CACHE COALESCED REJECTED", "ck_usage_dispatch"),
        CK("reserved_input_tokens>=0 AND reserved_output_tokens>=0 AND (request_hash IS NULL OR request_hash ~ '^[0-9a-f]{64}$')", name="ck_usage_reservation"),
        versioned('audit_json', 'ck_usage_audit'),
    )


class ContextSnapshot(Owned, Base):
    __tablename__ = "context_snapshots"
    snapshot_id = uid()
    run_id = Column(UUID(as_uuid=True), nullable=False)
    requirements_version = Column(Integer, nullable=False)
    model_ref = Column(String(200), nullable=False)
    prompt_version = Column(String(100), nullable=False)
    policy_version = Column(String(100), nullable=False)
    message_ids = Column(ARRAY(UUID(as_uuid=True)), nullable=False, server_default="{}")
    evidence_ids = Column(ARRAY(UUID(as_uuid=True)), nullable=False, server_default="{}")
    preference_snapshot = Column(Snapshot(), nullable=False)
    token_budget = Column(Integer, nullable=False)
    input_hash = Column(String(64), nullable=False)
    redacted_input_json = Column(Snapshot(), nullable=False)
    __table_args__ = (
        identity(__tablename__, "snapshot_id"), owner_fk("run_id", "runs", "run_id", name="fk_context_run"),
        FK(["run_id", "user_id", "requirements_version"], ["runs.run_id", "runs.user_id", "runs.requirements_version"], name="fk_context_requirements"),
        CK("requirements_version >= 1 AND token_budget >= 1 AND input_hash ~ '^[0-9a-f]{64}$'", name="ck_context_shape"),
        versioned("preference_snapshot", "ck_context_preferences"), versioned("redacted_input_json", "ck_context_input"),
    )


class Artifact(Owned, Base):
    __tablename__ = "run_artifacts"
    artifact_id = uid()
    run_id = Column(UUID(as_uuid=True), nullable=False)
    kind = Column(String(32), nullable=False)
    ref_id = Column(UUID(as_uuid=True), nullable=False)
    schema_version = Column(String(32), nullable=False, server_default="p0.v1")
    content_hash = Column(String(64), nullable=False)
    __table_args__ = (
        identity(__tablename__, "artifact_id"), owner_fk("run_id", "runs", "run_id", name="fk_artifact_run"),
        enum("kind", "REQUIREMENTS CONTEXT_SNAPSHOT EVIDENCE USAGE TRIP_REVISION PROPOSAL VERIFICATION_REPORT", "ck_artifact_kind"),
        CK("schema_version='p0.v1' AND content_hash ~ '^[0-9a-f]{64}$'", name="ck_artifact_shape"),
    )


class IdempotencyRecord(Owned, Base):
    __tablename__ = "idempotency_records"
    record_id = uid()
    operation = Column(String(200), nullable=False)
    idempotency_key = Column(UUID(as_uuid=True), nullable=False)
    request_hash = Column(String(64), nullable=False)
    resource_id = Column(UUID(as_uuid=True), nullable=False)
    resource_kind = Column(String(32), nullable=False)
    response_status = Column(Integer, nullable=False)
    response_json = Column(Snapshot(), nullable=False)
    expires_at = Column(AwareTimestamp(), nullable=False)
    __table_args__ = (
        identity(__tablename__, "record_id"),
        UQ("user_id", "operation", "idempotency_key", name="uq_idempotency_key"),
        CK("request_hash ~ '^[0-9a-f]{64}$' AND length(operation)>0 AND response_status BETWEEN 200 AND 299 AND expires_at>created_at", name="ck_idempotency_shape"),
        CK("operation !~* '(auth|login|logout|password)'", name="ck_no_auth_response_cache"),
        enum("resource_kind", "THREAD RUN TRIP PROPOSAL", "ck_idempotency_resource_kind"),
        versioned("response_json", "ck_idempotency_response"),
        CK("tm_request_safe(response_json)", name="ck_idempotency_no_credentials"),
    )


class PlanningExecutionGuard(Base):
    __tablename__ = "planning_execution_guard"
    singleton = Column(Boolean, primary_key=True)
    lock_scope = Column(String(32), nullable=False)
    __table_args__ = (CK("singleton", name="ck_planning_guard_singleton"),)
