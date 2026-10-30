"""Frozen SQL helpers belonging to revision 0002_p0_persistence; do not edit after acceptance."""

FUNCTIONS = r"""
CREATE FUNCTION tm_day_set_valid(v integer[]) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
 SELECT cardinality(v) BETWEEN 1 AND 3 AND v <@ ARRAY[1,2,3] AND array_position(v,NULL) IS NULL
   AND cardinality(v)=(SELECT count(DISTINCT e) FROM unnest(v) e)
$$;

CREATE FUNCTION tm_string_set_valid(v jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
 SELECT CASE WHEN jsonb_typeof(v) <> 'array' THEN false ELSE
   NOT EXISTS (SELECT 1 FROM jsonb_array_elements(v) e WHERE jsonb_typeof(e) <> 'string' OR length(e #>> '{}') NOT BETWEEN 1 AND 120)
   AND jsonb_array_length(v) = (SELECT count(DISTINCT e) FROM jsonb_array_elements(v) e)
 END
$$;

CREATE FUNCTION tm_json_values_valid(v jsonb) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE k text; child jsonb;
BEGIN
 IF jsonb_typeof(v)='object' THEN
   FOR k,child IN SELECT * FROM jsonb_each(v) LOOP
     IF k LIKE '%\_minor' ESCAPE '\' AND child <> 'null'::jsonb
        AND (jsonb_typeof(child)<>'number' OR child::text !~ '^[0-9]+$' OR child::numeric>9223372036854775807) THEN RETURN false; END IF;
     IF NOT tm_json_values_valid(child) THEN RETURN false; END IF;
   END LOOP;
   IF v ? 'amount_minor' THEN
     IF v->>'status'='UNKNOWN' AND v->'amount_minor'<>'null'::jsonb THEN RETURN false; END IF;
     IF v->>'status' IN ('KNOWN','ESTIMATED') AND (v->'amount_minor'='null'::jsonb) THEN RETURN false; END IF;
   END IF;
 ELSIF jsonb_typeof(v)='array' THEN
   FOR child IN SELECT * FROM jsonb_array_elements(v) LOOP
     IF NOT tm_json_values_valid(child) THEN RETURN false; END IF;
   END LOOP;
 END IF;
 RETURN true;
END $$;

CREATE FUNCTION tm_snapshot_valid(v jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
 SELECT coalesce(jsonb_typeof(v)='object' AND v->>'schema_version'='p0.v1' AND tm_json_values_valid(v),false)
$$;

CREATE FUNCTION tm_request_safe(v jsonb) RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE k text; child jsonb;
BEGIN
 IF jsonb_typeof(v)='object' THEN
   FOR k,child IN SELECT * FROM jsonb_each(v) LOOP
     IF lower(k) IN ('password','password_hash','cookie','set-cookie','authorization','session','session_id','csrf_token','api_key','llm_api_key') THEN RETURN false; END IF;
     IF NOT tm_request_safe(child) THEN RETURN false; END IF;
   END LOOP;
 ELSIF jsonb_typeof(v)='array' THEN
   FOR child IN SELECT * FROM jsonb_array_elements(v) LOOP IF NOT tm_request_safe(child) THEN RETURN false; END IF; END LOOP;
 END IF;
 RETURN true;
END $$;

CREATE FUNCTION tm_assert_owner(t text, k text, id uuid, owner_id uuid, run_key text DEFAULT NULL, expected_run uuid DEFAULT NULL)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE found_id uuid;
BEGIN
 IF id IS NULL THEN RAISE EXCEPTION 'Missing resource reference' USING ERRCODE='23503', CONSTRAINT='fk_reference_owner'; END IF;
 IF run_key IS NULL THEN
   EXECUTE format('SELECT %I FROM %I WHERE %I=$1 AND user_id=$2 FOR KEY SHARE',k,t,k) INTO found_id USING id,owner_id;
 ELSE
   EXECUTE format('SELECT %I FROM %I WHERE %I=$1 AND user_id=$2 AND %I=$3 FOR KEY SHARE',k,t,k,run_key) INTO found_id USING id,owner_id,expected_run;
 END IF;
 IF found_id IS NULL THEN RAISE EXCEPTION 'Resource reference is unavailable in this scope' USING ERRCODE='23503', CONSTRAINT='fk_reference_owner'; END IF;
END $$;

CREATE FUNCTION tm_check_json_evidence(v jsonb, owner_id uuid) RETURNS void LANGUAGE plpgsql AS $$
DECLARE k text; child jsonb; item jsonb;
BEGIN
 IF v IS NULL THEN RETURN; END IF;
 IF jsonb_typeof(v)='object' THEN
   FOR k,child IN SELECT * FROM jsonb_each(v) LOOP
     IF k IN ('evidence_ids','recommendation_evidence_ids') THEN
       FOR item IN SELECT * FROM jsonb_array_elements(child) LOOP
         PERFORM tm_assert_owner('evidence_items','evidence_id',(item #>> '{}')::uuid,owner_id);
       END LOOP;
     ELSE PERFORM tm_check_json_evidence(child,owner_id); END IF;
   END LOOP;
 ELSIF jsonb_typeof(v)='array' THEN
   FOR child IN SELECT * FROM jsonb_array_elements(v) LOOP PERFORM tm_check_json_evidence(child,owner_id); END LOOP;
 END IF;
END $$;

CREATE FUNCTION tm_guard_references() RETURNS trigger LANGUAGE plpgsql AS $$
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
     SELECT revision_id INTO found_id FROM trip_revisions WHERE trip_id=(NEW.result_ref->>'trip_id')::uuid AND revision=(NEW.result_ref->>'revision')::integer AND user_id=NEW.user_id FOR KEY SHARE;
     IF found_id IS NULL THEN RAISE EXCEPTION 'Unavailable run revision result' USING ERRCODE='23503',CONSTRAINT='fk_reference_owner'; END IF;
   ELSIF NEW.result_ref->>'kind'='PROPOSAL' THEN
     PERFORM tm_assert_owner('change_proposals','proposal_id',(NEW.result_ref->>'proposal_id')::uuid,NEW.user_id,'source_run_id',NEW.run_id);
   ELSE RAISE EXCEPTION 'Invalid run result reference' USING ERRCODE='23514',CONSTRAINT='ck_reference_kind'; END IF;
 END IF;
 RETURN NULL;
END $$;

CREATE FUNCTION tm_revision_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Revision snapshots are immutable' USING ERRCODE='23514',CONSTRAINT='ck_revision_immutable'; END $$;

CREATE FUNCTION tm_proposal_snapshot_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (to_jsonb(NEW)-ARRAY['status','confirmed_revision','updated_at']) IS DISTINCT FROM (to_jsonb(OLD)-ARRAY['status','confirmed_revision','updated_at']) THEN
   RAISE EXCEPTION 'Proposal content is immutable' USING ERRCODE='23514',CONSTRAINT='ck_proposal_immutable';
 END IF;
 RETURN NEW;
END $$;
"""

TRIGGERS = "\n".join(
    f"CREATE CONSTRAINT TRIGGER guard_{table}_references AFTER INSERT OR UPDATE ON {table} "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION tm_guard_references();"
    for table in ["trip_revisions", "context_snapshots", "change_proposals", "conversation_messages", "run_artifacts", "idempotency_records", "runs"]
) + """
CREATE TRIGGER immutable_revisions BEFORE UPDATE OR DELETE ON trip_revisions FOR EACH ROW EXECUTE FUNCTION tm_revision_immutable();
CREATE TRIGGER immutable_proposal_snapshot BEFORE UPDATE ON change_proposals FOR EACH ROW EXECUTE FUNCTION tm_proposal_snapshot_immutable();
"""
