"""Frozen P0 business persistence DDL; incremental from the accepted empty baseline."""
from alembic import op
from migrations.p0_02_guards import FUNCTIONS, TRIGGERS

revision = "0002_p0_persistence"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None

SCHEMA_SQL = r"""
CREATE TABLE users (
	user_id UUID NOT NULL, 
	username VARCHAR(128) NOT NULL, 
	username_normalized VARCHAR(32) NOT NULL, 
	password_hash TEXT NOT NULL, 
	status VARCHAR(16) DEFAULT 'ACTIVE' NOT NULL, 
	auth_version INTEGER DEFAULT '1' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_users PRIMARY KEY (user_id), 
	CONSTRAINT uq_users_normalized UNIQUE (username_normalized), 
	CONSTRAINT ck_username_normalized CHECK (username_normalized ~ '^[a-z0-9_]{3,32}$'), 
	CONSTRAINT ck_user_auth_version CHECK (auth_version >= 1), 
	CONSTRAINT ck_password_hash_present CHECK (length(password_hash) > 0), 
	CONSTRAINT ck_user_status CHECK (status IN ('ACTIVE','DISABLED'))
);

CREATE TABLE auth_sessions (
	session_digest VARCHAR(64) NOT NULL, 
	auth_version INTEGER NOT NULL, 
	absolute_expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	revoked_at TIMESTAMP WITH TIME ZONE, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_auth_sessions PRIMARY KEY (session_digest), 
	CONSTRAINT uq_auth_sessions_owner UNIQUE (session_digest, user_id), 
	CONSTRAINT uq_session_auth_snapshot UNIQUE (session_digest, user_id, auth_version), 
	CONSTRAINT ck_session_digest CHECK (session_digest ~ '^[0-9a-f]{64}$'), 
	CONSTRAINT ck_session_auth_version CHECK (auth_version >= 1), 
	CONSTRAINT ck_session_expiry CHECK (absolute_expires_at > created_at), 
	CONSTRAINT ck_session_revocation CHECK (revoked_at IS NULL OR revoked_at >= created_at)
);

CREATE TABLE threads (
	thread_id UUID NOT NULL, 
	title VARCHAR(200) NOT NULL, 
	next_message_sequence BIGINT DEFAULT '1' NOT NULL, 
	requirements_version INTEGER DEFAULT '0' NOT NULL, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_threads PRIMARY KEY (thread_id), 
	CONSTRAINT uq_threads_owner UNIQUE (thread_id, user_id), 
	CONSTRAINT ck_thread_counters CHECK (next_message_sequence >= 1 AND requirements_version >= 0)
);

CREATE TABLE conversation_messages (
	message_id UUID NOT NULL, 
	thread_id UUID NOT NULL, 
	sequence BIGINT NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	content TEXT NOT NULL, 
	status VARCHAR(16) DEFAULT 'COMPLETED' NOT NULL, 
	client_message_id UUID, 
	request_hash VARCHAR(64), 
	run_id UUID, 
	emission_key VARCHAR(100), 
	references_json JSONB DEFAULT '[]' NOT NULL, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_conversation_messages PRIMARY KEY (message_id), 
	CONSTRAINT uq_conversation_messages_owner UNIQUE (message_id, user_id), 
	CONSTRAINT uq_message_run_input UNIQUE (message_id, thread_id, user_id, run_id, role), 
	CONSTRAINT uq_message_sequence UNIQUE (thread_id, sequence), 
	CONSTRAINT uq_message_client UNIQUE (user_id, thread_id, client_message_id), 
	CONSTRAINT uq_message_emission UNIQUE (run_id, emission_key), 
	CONSTRAINT ck_message_shape CHECK (sequence >= 1 AND length(content) BETWEEN 1 AND 20000), 
	CONSTRAINT ck_message_role CHECK (role IN ('user','assistant')), 
	CONSTRAINT ck_message_status CHECK (status IN ('PENDING','COMPLETED','FAILED','CANCELLED')), 
	CONSTRAINT ck_message_role_keys CHECK ((role='user' AND client_message_id IS NOT NULL AND request_hash IS NOT NULL AND request_hash ~ '^[0-9a-f]{64}$' AND emission_key IS NULL) OR (role='assistant' AND client_message_id IS NULL AND request_hash IS NULL AND run_id IS NOT NULL AND emission_key IS NOT NULL AND length(emission_key) > 0)), 
	CONSTRAINT ck_message_references CHECK (jsonb_typeof(references_json)='array')
);

CREATE TABLE user_memories (
	memory_id UUID NOT NULL, 
	key VARCHAR(40) NOT NULL, 
	value JSONB, 
	version INTEGER NOT NULL, 
	confirmed BOOLEAN DEFAULT true NOT NULL, 
	source VARCHAR(32) DEFAULT 'MANUAL' NOT NULL, 
	scope VARCHAR(16) DEFAULT 'GLOBAL' NOT NULL, 
	deleted_at TIMESTAMP WITH TIME ZONE, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_user_memories PRIMARY KEY (memory_id), 
	CONSTRAINT uq_user_memories_owner UNIQUE (memory_id, user_id), 
	CONSTRAINT uq_memory_key UNIQUE (user_id, key, scope), 
	CONSTRAINT ck_memory_version_scope CHECK (version >= 1 AND confirmed AND scope='GLOBAL'), 
	CONSTRAINT ck_memory_source CHECK (source IN ('MANUAL','EXPLICIT_CONVERSATION')), 
	CONSTRAINT ck_memory_key CHECK (key IN ('pace','max_walk_minutes_per_day','dietary_restrictions','prefer_indoor')), 
	CONSTRAINT ck_memory_value CHECK ((deleted_at IS NOT NULL AND value IS NULL) OR (deleted_at IS NULL AND value IS NOT NULL AND ((key='pace' AND value IN ('"RELAXED"'::jsonb,'"BALANCED"'::jsonb,'"COMPACT"'::jsonb)) OR (key='max_walk_minutes_per_day' AND jsonb_typeof(value)='number' AND value::text ~ '^[0-9]+$' AND value::numeric BETWEEN 0 AND 720) OR (key='prefer_indoor' AND jsonb_typeof(value)='boolean') OR (key='dietary_restrictions' AND tm_string_set_valid(value)))))
);

CREATE TABLE trips (
	trip_id UUID NOT NULL, 
	origin_thread_id UUID NOT NULL, 
	title VARCHAR(200) NOT NULL, 
	status VARCHAR(16) DEFAULT 'DRAFT' NOT NULL, 
	current_revision INTEGER NOT NULL, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_trips PRIMARY KEY (trip_id), 
	CONSTRAINT uq_trips_owner UNIQUE (trip_id, user_id), 
	CONSTRAINT ck_trip_head CHECK (current_revision >= 1 AND status='DRAFT')
);

CREATE TABLE trip_revisions (
	revision_id UUID NOT NULL, 
	trip_id UUID NOT NULL, 
	revision INTEGER NOT NULL, 
	source_run_id UUID NOT NULL, 
	submission_key VARCHAR(100) NOT NULL, 
	itinerary_json JSONB NOT NULL, 
	report_json JSONB NOT NULL, 
	evidence_ids UUID[] DEFAULT '{}' NOT NULL, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_trip_revisions PRIMARY KEY (revision_id), 
	CONSTRAINT uq_trip_revisions_owner UNIQUE (revision_id, user_id), 
	CONSTRAINT uq_revision_owner_number UNIQUE (trip_id, user_id, revision), 
	CONSTRAINT uq_trip_revision UNIQUE (trip_id, revision), 
	CONSTRAINT uq_revision_submission UNIQUE (source_run_id, submission_key), 
	CONSTRAINT ck_revision_shape CHECK (revision >= 1 AND length(submission_key) > 0), 
	CONSTRAINT ck_revision_itinerary CHECK (itinerary_json IS NULL OR tm_snapshot_valid(itinerary_json)), 
	CONSTRAINT ck_revision_report CHECK (report_json IS NULL OR tm_snapshot_valid(report_json))
);

CREATE TABLE runs (
	run_id UUID NOT NULL, 
	thread_id UUID NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	status VARCHAR(24) DEFAULT 'QUEUED' NOT NULL, 
	stage VARCHAR(32) DEFAULT 'ACCEPTED' NOT NULL, 
	requirements_version INTEGER NOT NULL, 
	request_json JSONB NOT NULL, 
	input_message_id UUID NOT NULL, 
	input_message_role VARCHAR(16) DEFAULT 'user' NOT NULL, 
	requirements_snapshot JSONB, 
	preference_snapshot JSONB, 
	target_trip_id UUID, 
	base_revision INTEGER, 
	result_ref JSONB, 
	error_json JSONB, 
	usage_ref UUID, 
	execution_owner_id VARCHAR(100), 
	auth_version INTEGER NOT NULL, 
	session_digest VARCHAR(64) NOT NULL, 
	attempt INTEGER DEFAULT '1' NOT NULL, 
	next_event_sequence BIGINT DEFAULT '1' NOT NULL, 
	cancel_requested_at TIMESTAMP WITH TIME ZONE, 
	started_at TIMESTAMP WITH TIME ZONE, 
	finished_at TIMESTAMP WITH TIME ZONE, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_runs PRIMARY KEY (run_id), 
	CONSTRAINT uq_runs_owner UNIQUE (run_id, user_id), 
	CONSTRAINT uq_run_thread_owner UNIQUE (run_id, thread_id, user_id), 
	CONSTRAINT uq_run_requirements UNIQUE (run_id, user_id, requirements_version), 
	CONSTRAINT uq_run_target_version UNIQUE (run_id, target_trip_id, user_id, base_revision), 
	CONSTRAINT ck_run_counters CHECK (requirements_version >= 1 AND auth_version >= 1 AND attempt >= 1 AND next_event_sequence >= 1 AND input_message_role='user'), 
	CONSTRAINT ck_run_target CHECK ((kind='GENERATE' AND target_trip_id IS NULL AND base_revision IS NULL) OR (kind='MODIFY' AND target_trip_id IS NOT NULL AND base_revision IS NOT NULL AND base_revision >= 1)), 
	CONSTRAINT ck_run_kind CHECK (kind IN ('GENERATE','MODIFY')), 
	CONSTRAINT ck_run_status_p0 CHECK (status IN ('QUEUED','RUNNING','SUCCEEDED','FAILED','CANCEL_REQUESTED','CANCELLED')), 
	CONSTRAINT ck_run_stage CHECK (stage IN ('ACCEPTED','NORMALIZING','READING_PREFERENCES','RESEARCHING','GROUNDING','BUILDING_CONTEXT','PLANNING','CHECKING','REPAIRING','SAVING','FINISHED')), 
	CONSTRAINT ck_run_outcome CHECK ((status='SUCCEEDED' AND result_ref IS NOT NULL AND error_json IS NULL AND finished_at IS NOT NULL) OR (status='FAILED' AND result_ref IS NULL AND error_json IS NOT NULL AND finished_at IS NOT NULL) OR (status='CANCELLED' AND result_ref IS NULL AND finished_at IS NOT NULL) OR (status IN ('QUEUED','RUNNING','CANCEL_REQUESTED') AND result_ref IS NULL AND error_json IS NULL AND finished_at IS NULL)), 
	CONSTRAINT ck_run_request_json CHECK (request_json IS NULL OR tm_snapshot_valid(request_json)), 
	CONSTRAINT ck_run_requirements_snapshot CHECK (requirements_snapshot IS NULL OR tm_snapshot_valid(requirements_snapshot)), 
	CONSTRAINT ck_run_preference_snapshot CHECK (preference_snapshot IS NULL OR tm_snapshot_valid(preference_snapshot)), 
	CONSTRAINT ck_run_result_ref CHECK (result_ref IS NULL OR tm_snapshot_valid(result_ref)), 
	CONSTRAINT ck_run_error_json CHECK (error_json IS NULL OR tm_snapshot_valid(error_json)), 
	CONSTRAINT ck_run_no_credentials CHECK (tm_request_safe(request_json))
);

CREATE TABLE run_events (
	event_id UUID NOT NULL, 
	run_id UUID NOT NULL, 
	sequence BIGINT NOT NULL, 
	type VARCHAR(40) NOT NULL, 
	payload JSONB NOT NULL, 
	timestamp TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_run_events PRIMARY KEY (event_id), 
	CONSTRAINT uq_run_events_owner UNIQUE (event_id, user_id), 
	CONSTRAINT uq_event_sequence UNIQUE (run_id, sequence), 
	CONSTRAINT ck_event_sequence CHECK (sequence >= 1), 
	CONSTRAINT ck_event_payload CHECK (payload IS NULL OR tm_snapshot_valid(payload)), 
	CONSTRAINT ck_event_type_p0 CHECK (type IN ('run.started','stage.changed','day.ready','verification.completed','proposal.ready','run.completed','run.failed','run.cancelled'))
);

CREATE TABLE change_proposals (
	proposal_id UUID NOT NULL, 
	trip_id UUID NOT NULL, 
	source_run_id UUID NOT NULL, 
	creation_key VARCHAR(32) DEFAULT 'create_proposal' NOT NULL, 
	base_revision INTEGER NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	itinerary_json JSONB NOT NULL, 
	report_json JSONB NOT NULL, 
	diff_json JSONB NOT NULL, 
	impact_days INTEGER[] NOT NULL, 
	status VARCHAR(16) DEFAULT 'READY' NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	confirmed_revision INTEGER, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_change_proposals PRIMARY KEY (proposal_id), 
	CONSTRAINT uq_change_proposals_owner UNIQUE (proposal_id, user_id), 
	CONSTRAINT uq_proposal_action UNIQUE (source_run_id, creation_key), 
	CONSTRAINT ck_proposal_shape CHECK (base_revision >= 1 AND content_hash ~ '^[0-9a-f]{64}$' AND creation_key='create_proposal'), 
	CONSTRAINT ck_proposal_days CHECK (tm_day_set_valid(impact_days)), 
	CONSTRAINT ck_proposal_expiry CHECK (expires_at > created_at), 
	CONSTRAINT ck_proposal_confirmation CHECK ((status='CONFIRMED' AND confirmed_revision IS NOT NULL AND confirmed_revision=base_revision+1) OR (status<>'CONFIRMED' AND confirmed_revision IS NULL)), 
	CONSTRAINT ck_proposal_status CHECK (status IN ('READY','CONFIRMED','EXPIRED','REJECTED')), 
	CONSTRAINT ck_proposal_itinerary_json CHECK (itinerary_json IS NULL OR tm_snapshot_valid(itinerary_json)), 
	CONSTRAINT ck_proposal_report_json CHECK (report_json IS NULL OR tm_snapshot_valid(report_json)), 
	CONSTRAINT ck_proposal_diff_json CHECK (diff_json IS NULL OR tm_snapshot_valid(diff_json))
);

CREATE TABLE evidence_items (
	evidence_id UUID NOT NULL, 
	run_id UUID NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	provider VARCHAR(100) NOT NULL, 
	source_url TEXT, 
	observed_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE, 
	data_origin VARCHAR(16) NOT NULL, 
	normalized_json JSONB NOT NULL, 
	raw_excerpt TEXT, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_evidence_items PRIMARY KEY (evidence_id), 
	CONSTRAINT uq_evidence_items_owner UNIQUE (evidence_id, user_id), 
	CONSTRAINT ck_evidence_expiry CHECK (expires_at IS NULL OR expires_at > observed_at), 
	CONSTRAINT ck_evidence_kind CHECK (kind IN ('WEB','PLACE','ROUTE','OPENING','WEATHER','FIXTURE')), 
	CONSTRAINT ck_evidence_source_url CHECK (source_url IS NULL OR source_url ~ '^https://'), 
	CONSTRAINT ck_evidence_origin CHECK (data_origin IN ('FIXTURE','REAL')), 
	CONSTRAINT ck_evidence_snapshot CHECK (normalized_json IS NULL OR tm_snapshot_valid(normalized_json))
);

CREATE TABLE usage_records (
	usage_id UUID NOT NULL, 
	run_id UUID NOT NULL, 
	invocation_id UUID NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	provider VARCHAR(100) NOT NULL, 
	model VARCHAR(200), 
	status VARCHAR(16) NOT NULL, 
	attempt INTEGER NOT NULL, 
	input_tokens BIGINT, 
	output_tokens BIGINT, 
	estimated_cost_minor BIGINT, 
	pricing_version VARCHAR(100), 
	started_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	finished_at TIMESTAMP WITH TIME ZONE, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_usage_records PRIMARY KEY (usage_id), 
	CONSTRAINT uq_usage_records_owner UNIQUE (usage_id, user_id), 
	CONSTRAINT uq_usage_run_owner UNIQUE (usage_id, run_id, user_id), 
	CONSTRAINT uq_usage_attempt UNIQUE (invocation_id, attempt), 
	CONSTRAINT ck_usage_counts CHECK (attempt >= 1 AND (input_tokens IS NULL OR input_tokens >= 0) AND (output_tokens IS NULL OR output_tokens >= 0) AND (estimated_cost_minor IS NULL OR estimated_cost_minor >= 0)), 
	CONSTRAINT ck_usage_time CHECK (finished_at IS NULL OR finished_at >= started_at), 
	CONSTRAINT ck_usage_status CHECK (status IN ('PENDING','SUCCEEDED','FAILED','PARTIAL','UNKNOWN'))
);

CREATE TABLE context_snapshots (
	snapshot_id UUID NOT NULL, 
	run_id UUID NOT NULL, 
	requirements_version INTEGER NOT NULL, 
	model_ref VARCHAR(200) NOT NULL, 
	prompt_version VARCHAR(100) NOT NULL, 
	policy_version VARCHAR(100) NOT NULL, 
	message_ids UUID[] DEFAULT '{}' NOT NULL, 
	evidence_ids UUID[] DEFAULT '{}' NOT NULL, 
	preference_snapshot JSONB NOT NULL, 
	token_budget INTEGER NOT NULL, 
	input_hash VARCHAR(64) NOT NULL, 
	redacted_input_json JSONB NOT NULL, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_context_snapshots PRIMARY KEY (snapshot_id), 
	CONSTRAINT uq_context_snapshots_owner UNIQUE (snapshot_id, user_id), 
	CONSTRAINT ck_context_shape CHECK (requirements_version >= 1 AND token_budget >= 1 AND input_hash ~ '^[0-9a-f]{64}$'), 
	CONSTRAINT ck_context_preferences CHECK (preference_snapshot IS NULL OR tm_snapshot_valid(preference_snapshot)), 
	CONSTRAINT ck_context_input CHECK (redacted_input_json IS NULL OR tm_snapshot_valid(redacted_input_json))
);

CREATE TABLE run_artifacts (
	artifact_id UUID NOT NULL, 
	run_id UUID NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	ref_id UUID NOT NULL, 
	schema_version VARCHAR(32) DEFAULT 'p0.v1' NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_run_artifacts PRIMARY KEY (artifact_id), 
	CONSTRAINT uq_run_artifacts_owner UNIQUE (artifact_id, user_id), 
	CONSTRAINT ck_artifact_kind CHECK (kind IN ('REQUIREMENTS','CONTEXT_SNAPSHOT','EVIDENCE','USAGE','TRIP_REVISION','PROPOSAL','VERIFICATION_REPORT')), 
	CONSTRAINT ck_artifact_shape CHECK (schema_version='p0.v1' AND content_hash ~ '^[0-9a-f]{64}$')
);

CREATE TABLE idempotency_records (
	record_id UUID NOT NULL, 
	operation VARCHAR(200) NOT NULL, 
	idempotency_key UUID NOT NULL, 
	request_hash VARCHAR(64) NOT NULL, 
	resource_id UUID NOT NULL, 
	resource_kind VARCHAR(32) NOT NULL, 
	response_status INTEGER NOT NULL, 
	response_json JSONB NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	user_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_idempotency_records PRIMARY KEY (record_id), 
	CONSTRAINT uq_idempotency_records_owner UNIQUE (record_id, user_id), 
	CONSTRAINT uq_idempotency_key UNIQUE (user_id, operation, idempotency_key), 
	CONSTRAINT ck_idempotency_shape CHECK (request_hash ~ '^[0-9a-f]{64}$' AND length(operation)>0 AND response_status BETWEEN 200 AND 299 AND expires_at>created_at), 
	CONSTRAINT ck_no_auth_response_cache CHECK (operation !~* '(auth|login|logout|password)'), 
	CONSTRAINT ck_idempotency_resource_kind CHECK (resource_kind IN ('THREAD','RUN','TRIP','PROPOSAL')), 
	CONSTRAINT ck_idempotency_response CHECK (response_json IS NULL OR tm_snapshot_valid(response_json)), 
	CONSTRAINT ck_idempotency_no_credentials CHECK (tm_request_safe(response_json))
);

ALTER TABLE auth_sessions ADD CONSTRAINT fk_auth_sessions_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE threads ADD CONSTRAINT fk_threads_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE conversation_messages ADD CONSTRAINT fk_conversation_messages_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE conversation_messages ADD CONSTRAINT fk_message_run_thread FOREIGN KEY(run_id, thread_id, user_id) REFERENCES runs (run_id, thread_id, user_id) DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE conversation_messages ADD CONSTRAINT fk_message_thread FOREIGN KEY(thread_id, user_id) REFERENCES threads (thread_id, user_id) NOT DEFERRABLE;

ALTER TABLE user_memories ADD CONSTRAINT fk_user_memories_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE trips ADD CONSTRAINT fk_trip_current_revision FOREIGN KEY(trip_id, user_id, current_revision) REFERENCES trip_revisions (trip_id, user_id, revision) DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE trips ADD CONSTRAINT fk_trip_thread FOREIGN KEY(origin_thread_id, user_id) REFERENCES threads (thread_id, user_id) NOT DEFERRABLE;

ALTER TABLE trips ADD CONSTRAINT fk_trips_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE trip_revisions ADD CONSTRAINT fk_revision_run FOREIGN KEY(source_run_id, user_id) REFERENCES runs (run_id, user_id) NOT DEFERRABLE;

ALTER TABLE trip_revisions ADD CONSTRAINT fk_revision_trip FOREIGN KEY(trip_id, user_id) REFERENCES trips (trip_id, user_id) NOT DEFERRABLE;

ALTER TABLE trip_revisions ADD CONSTRAINT fk_trip_revisions_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE runs ADD CONSTRAINT fk_run_base_revision FOREIGN KEY(target_trip_id, user_id, base_revision) REFERENCES trip_revisions (trip_id, user_id, revision);

ALTER TABLE runs ADD CONSTRAINT fk_run_input_message FOREIGN KEY(input_message_id, thread_id, user_id, run_id, input_message_role) REFERENCES conversation_messages (message_id, thread_id, user_id, run_id, role) DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE runs ADD CONSTRAINT fk_run_session FOREIGN KEY(session_digest, user_id, auth_version) REFERENCES auth_sessions (session_digest, user_id, auth_version);

ALTER TABLE runs ADD CONSTRAINT fk_run_target_trip FOREIGN KEY(target_trip_id, user_id) REFERENCES trips (trip_id, user_id) NOT DEFERRABLE;

ALTER TABLE runs ADD CONSTRAINT fk_run_thread FOREIGN KEY(thread_id, user_id) REFERENCES threads (thread_id, user_id) NOT DEFERRABLE;

ALTER TABLE runs ADD CONSTRAINT fk_run_usage FOREIGN KEY(usage_ref, run_id, user_id) REFERENCES usage_records (usage_id, run_id, user_id) DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE runs ADD CONSTRAINT fk_runs_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE run_events ADD CONSTRAINT fk_event_run FOREIGN KEY(run_id, user_id) REFERENCES runs (run_id, user_id) NOT DEFERRABLE;

ALTER TABLE run_events ADD CONSTRAINT fk_run_events_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE change_proposals ADD CONSTRAINT fk_change_proposals_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE change_proposals ADD CONSTRAINT fk_proposal_base FOREIGN KEY(trip_id, user_id, base_revision) REFERENCES trip_revisions (trip_id, user_id, revision);

ALTER TABLE change_proposals ADD CONSTRAINT fk_proposal_confirmed FOREIGN KEY(trip_id, user_id, confirmed_revision) REFERENCES trip_revisions (trip_id, user_id, revision);

ALTER TABLE change_proposals ADD CONSTRAINT fk_proposal_run FOREIGN KEY(source_run_id, user_id) REFERENCES runs (run_id, user_id) NOT DEFERRABLE;

ALTER TABLE change_proposals ADD CONSTRAINT fk_proposal_run_target FOREIGN KEY(source_run_id, trip_id, user_id, base_revision) REFERENCES runs (run_id, target_trip_id, user_id, base_revision);

ALTER TABLE change_proposals ADD CONSTRAINT fk_proposal_trip FOREIGN KEY(trip_id, user_id) REFERENCES trips (trip_id, user_id) NOT DEFERRABLE;

ALTER TABLE evidence_items ADD CONSTRAINT fk_evidence_items_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE evidence_items ADD CONSTRAINT fk_evidence_run FOREIGN KEY(run_id, user_id) REFERENCES runs (run_id, user_id) NOT DEFERRABLE;

ALTER TABLE usage_records ADD CONSTRAINT fk_usage_records_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE usage_records ADD CONSTRAINT fk_usage_run FOREIGN KEY(run_id, user_id) REFERENCES runs (run_id, user_id) NOT DEFERRABLE;

ALTER TABLE context_snapshots ADD CONSTRAINT fk_context_requirements FOREIGN KEY(run_id, user_id, requirements_version) REFERENCES runs (run_id, user_id, requirements_version);

ALTER TABLE context_snapshots ADD CONSTRAINT fk_context_run FOREIGN KEY(run_id, user_id) REFERENCES runs (run_id, user_id) NOT DEFERRABLE;

ALTER TABLE context_snapshots ADD CONSTRAINT fk_context_snapshots_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE run_artifacts ADD CONSTRAINT fk_artifact_run FOREIGN KEY(run_id, user_id) REFERENCES runs (run_id, user_id) NOT DEFERRABLE;

ALTER TABLE run_artifacts ADD CONSTRAINT fk_run_artifacts_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

ALTER TABLE idempotency_records ADD CONSTRAINT fk_idempotency_records_user_id FOREIGN KEY(user_id) REFERENCES users (user_id);

CREATE INDEX ix_threads_page ON threads (user_id, created_at, thread_id);

CREATE INDEX ix_trips_page ON trips (user_id, created_at, trip_id);

CREATE UNIQUE INDEX uq_run_active_thread ON runs (thread_id) WHERE status IN ('QUEUED','RUNNING','CANCEL_REQUESTED','WAITING_INPUT');

CREATE UNIQUE INDEX uq_run_active_user ON runs (user_id) WHERE status IN ('QUEUED','RUNNING','CANCEL_REQUESTED','WAITING_INPUT');
"""


def upgrade():
    connection = op.get_bind()
    connection.exec_driver_sql(FUNCTIONS, execution_options={"no_parameters": True})
    connection.exec_driver_sql(SCHEMA_SQL, execution_options={"no_parameters": True})
    connection.exec_driver_sql(TRIGGERS, execution_options={"no_parameters": True})


def downgrade():
    raise RuntimeError("Destructive P0-02 downgrade is disabled; restore a reviewed backup instead")
