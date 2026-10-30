"""Bind TRIP_DRAFT results to their producing run; preserve frozen 0002 SQL."""
from alembic import op

revision = "0003_run_result_source"
down_revision = "0002_p0_persistence"
branch_labels = None
depends_on = None

# Frozen replacement: all existing reference branches retain their 0002 checks.
REFERENCE_GUARD_SQL = r"""
CREATE OR REPLACE FUNCTION tm_guard_references() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE id uuid; item jsonb; t text; k text; r text; found_id uuid;
 source_kind text; source_thread uuid; source_target uuid; source_base integer; origin_thread uuid;
BEGIN
 IF TG_TABLE_NAME='trip_revisions' THEN
   SELECT kind,thread_id,target_trip_id,base_revision INTO source_kind,source_thread,source_target,source_base FROM runs WHERE run_id=NEW.source_run_id AND user_id=NEW.user_id FOR KEY SHARE;
   SELECT origin_thread_id INTO origin_thread FROM trips WHERE trip_id=NEW.trip_id AND user_id=NEW.user_id FOR KEY SHARE;
   IF (NEW.revision=1 AND (source_kind<>'GENERATE' OR source_thread<>origin_thread)) OR
      (NEW.revision>1 AND (source_kind<>'MODIFY' OR source_target IS DISTINCT FROM NEW.trip_id OR source_base IS DISTINCT FROM NEW.revision-1)) THEN
     RAISE EXCEPTION 'Revision source does not match its target version' USING ERRCODE='23514',CONSTRAINT='ck_revision_source';
   END IF;
   FOREACH id IN ARRAY NEW.evidence_ids LOOP PERFORM tm_assert_owner('evidence_items','evidence_id',id,NEW.user_id); END LOOP;
   PERFORM tm_check_json_evidence(NEW.itinerary_json,NEW.user_id);
   PERFORM tm_check_json_evidence(NEW.report_json,NEW.user_id);
 ELSIF TG_TABLE_NAME='context_snapshots' THEN
   FOREACH id IN ARRAY NEW.message_ids LOOP PERFORM tm_assert_owner('conversation_messages','message_id',id,NEW.user_id); END LOOP;
   FOREACH id IN ARRAY NEW.evidence_ids LOOP PERFORM tm_assert_owner('evidence_items','evidence_id',id,NEW.user_id); END LOOP;
 ELSIF TG_TABLE_NAME='change_proposals' THEN
   PERFORM tm_check_json_evidence(NEW.itinerary_json,NEW.user_id);
   PERFORM tm_check_json_evidence(NEW.report_json,NEW.user_id);
 ELSIF TG_TABLE_NAME='conversation_messages' THEN
   FOR item IN SELECT * FROM jsonb_array_elements(NEW.references_json) LOOP
     IF item->>'kind'='TRIP_REVISION' THEN
       SELECT revision_id INTO found_id FROM trip_revisions WHERE trip_id=(item->>'id')::uuid AND revision=(item->>'revision')::integer AND user_id=NEW.user_id FOR KEY SHARE;
       IF found_id IS NULL THEN RAISE EXCEPTION 'Unavailable message revision' USING ERRCODE='23503',CONSTRAINT='fk_reference_owner'; END IF;
     ELSIF item->>'kind'='PROPOSAL' THEN PERFORM tm_assert_owner('change_proposals','proposal_id',(item->>'id')::uuid,NEW.user_id);
     ELSIF item->>'kind'='EVIDENCE' THEN PERFORM tm_assert_owner('evidence_items','evidence_id',(item->>'id')::uuid,NEW.user_id);
     ELSE RAISE EXCEPTION 'Invalid message reference' USING ERRCODE='23514',CONSTRAINT='ck_reference_kind'; END IF;
   END LOOP;
 ELSIF TG_TABLE_NAME='run_artifacts' THEN
   IF NEW.kind='VERIFICATION_REPORT' THEN
     SELECT revision_id INTO found_id FROM trip_revisions WHERE revision_id=NEW.ref_id AND user_id=NEW.user_id AND source_run_id=NEW.run_id FOR KEY SHARE;
     IF found_id IS NULL THEN
       PERFORM tm_assert_owner('change_proposals','proposal_id',NEW.ref_id,NEW.user_id,'source_run_id',NEW.run_id);
     END IF;
     RETURN NULL;
   END IF;
   CASE NEW.kind
    WHEN 'REQUIREMENTS' THEN t:='runs'; k:='run_id'; r:='run_id';
    WHEN 'CONTEXT_SNAPSHOT' THEN t:='context_snapshots'; k:='snapshot_id'; r:='run_id';
    WHEN 'EVIDENCE' THEN t:='evidence_items'; k:='evidence_id'; r:='run_id';
    WHEN 'USAGE' THEN t:='usage_records'; k:='usage_id'; r:='run_id';
    WHEN 'TRIP_REVISION' THEN t:='trip_revisions'; k:='revision_id'; r:='source_run_id';
    WHEN 'PROPOSAL' THEN t:='change_proposals'; k:='proposal_id'; r:='source_run_id';
   END CASE;
   PERFORM tm_assert_owner(t,k,NEW.ref_id,NEW.user_id,r,NEW.run_id);
 ELSIF TG_TABLE_NAME='idempotency_records' THEN
   CASE NEW.resource_kind
    WHEN 'THREAD' THEN t:='threads'; k:='thread_id';
    WHEN 'RUN' THEN t:='runs'; k:='run_id';
    WHEN 'TRIP' THEN t:='trips'; k:='trip_id';
    WHEN 'PROPOSAL' THEN t:='change_proposals'; k:='proposal_id';
   END CASE;
   PERFORM tm_assert_owner(t,k,NEW.resource_id,NEW.user_id);
 ELSIF TG_TABLE_NAME='runs' AND NEW.result_ref IS NOT NULL THEN
   IF NEW.result_ref->>'kind'='TRIP_DRAFT' THEN
     SELECT revision_id INTO found_id FROM trip_revisions WHERE trip_id=(NEW.result_ref->>'trip_id')::uuid AND revision=(NEW.result_ref->>'revision')::integer AND user_id=NEW.user_id AND source_run_id=NEW.run_id FOR KEY SHARE;
     IF found_id IS NULL THEN RAISE EXCEPTION 'Unavailable run revision result' USING ERRCODE='23503',CONSTRAINT='fk_reference_owner'; END IF;
   ELSIF NEW.result_ref->>'kind'='PROPOSAL' THEN
     PERFORM tm_assert_owner('change_proposals','proposal_id',(NEW.result_ref->>'proposal_id')::uuid,NEW.user_id,'source_run_id',NEW.run_id);
   ELSE RAISE EXCEPTION 'Invalid run result reference' USING ERRCODE='23514',CONSTRAINT='ck_reference_kind'; END IF;
 END IF;
 RETURN NULL;
END $$;
"""


def upgrade():
    op.get_bind().exec_driver_sql(REFERENCE_GUARD_SQL, execution_options={"no_parameters": True})


def downgrade():
    raise RuntimeError("Downgrade would remove result provenance protection; use a reviewed forward migration")
