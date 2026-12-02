import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from pydantic import TypeAdapter
from sqlalchemy import func, inspect, select, text, update
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from app.config import ROOT
from app.persistence.database import PersistenceError, transaction
from app.persistence.models import (
    Artifact, AuthSession, Base, ContextSnapshot, Evidence, IdempotencyRecord,
    Memory, Message, Proposal, Run, RunEvent, Thread, Trip, TripRevision, Usage, User,
)
from app.persistence.repositories import UserResources, UserScope, request_fingerprint
from app.persistence.types import snapshot
from tests.conftest import RACES
from tests.persistence_support import actor, submission, isolated_database, end_fixture_run


def graph(engine, *, legacy_usage=False):
    """Storage-only fixture: not a generated itinerary or completed business flow."""
    with transaction(engine) as session:
        user = actor(session)
        repo = UserResources(session,user.scope)
        run = submission(session,user)
        evidence = repo.record_evidence(run.run_id,'WEB','fixture',datetime.now(timezone.utc),
            datetime.now(timezone.utc)+timedelta(days=1),'FIXTURE',{'notice':'storage fixture'})
        if legacy_usage:
            # Frozen pre-0004 databases cannot use the current Usage mapper's
            # new columns. Seed the same old row through its historical shape.
            usage_id=uuid4()
            session.execute(text('INSERT INTO usage_records(usage_id,user_id,run_id,invocation_id,kind,provider,status,attempt,started_at) VALUES (:id,:user,:run,:inv,:kind,:provider,:status,1,now())'),
                {'id':usage_id,'user':user.user_id,'run':run.run_id,'inv':uuid4(),'kind':'MODEL','provider':'fixture','status':'UNKNOWN'})
        else:
            usage_id=repo.record_usage(run.run_id,uuid4(),'MODEL','fixture','UNKNOWN',1,datetime.now(timezone.utc)).usage_id
        context = repo.record_context(run.run_id,'fixture','p0.test','test',[run.input_message_id],
            [evidence.evidence_id],{},12000,'a'*64,{'data_origin':'FIXTURE'})
        artifact = repo.record_artifact(run.run_id,'CONTEXT_SNAPSHOT',context.snapshot_id,'a'*64)
        event = repo.append_event(run.run_id,'run.started',{'stage':'ACCEPTED'})
        revision,_ = repo.create_trip_revision(run.thread_id,run.run_id,'FIXTURE trip',
            {'data_origin':'FIXTURE','costs':[{'amount_minor':None,'status':'UNKNOWN'}]},
            {'data_origin':'FIXTURE'},[evidence.evidence_id])
        end_fixture_run(session,run)
        modify = submission(session,user,run.thread_id,kind='MODIFY',target_trip_id=revision.trip_id,base_revision=1)
        proposal = repo.record_proposal(modify.run_id,revision.trip_id,1,'b'*64,
            {'data_origin':'FIXTURE'},{'data_origin':'FIXTURE'},{'days':[2]},[2],datetime.now(timezone.utc)+timedelta(days=1))
        identities = dict(run=run.run_id,thread=run.thread_id,message=run.input_message_id,
            evidence=evidence.evidence_id,usage=usage_id,context=context.snapshot_id,
            artifact=artifact.artifact_id,event=event.event_id,trip=revision.trip_id,
            revision=revision.revision_id,modify=modify.run_id,proposal=proposal.proposal_id)
    return user,identities


def db_reject(engine, operation, state, constraint=None):
    with pytest.raises(IntegrityError) as error:
        with Session(engine) as session, session.begin():
            operation(session)
            session.flush()
    assert error.value.orig.sqlstate == state
    if constraint is not None:
        assert error.value.orig.diag.constraint_name in ([constraint] if isinstance(constraint,str) else constraint)


def race(engine, name, operations):
    barrier = Barrier(len(operations))
    def execute(operation):
        pid = None
        try:
            with transaction(engine) as session:
                pid = session.scalar(text('SELECT pg_backend_pid()'))
                barrier.wait(timeout=5)
                result = operation(session)
            return {'pid':pid,'result':'OK','value':result}
        except PersistenceError as exc:
            return {'pid':pid,'result':exc.code,'constraint':exc.constraint}
    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        futures = [pool.submit(execute, operation) for operation in operations]
        results = [future.result(timeout=15) for future in futures]
    assert len({row['pid'] for row in results}) == len(operations)
    RACES.append({'scenario':name,'independent_postgresql_connections':True,'results':results})
    return results


def clone_row(session, model, key, value, replacements):
    row = session.scalar(select(model).where(key==value))
    values = {column.key:getattr(row,column.key) for column in model.__table__.columns}
    values.update(replacements)
    session.add(model(**values))


def test_empty_database_upgrade_to_head():
    with isolated_database() as engine:
        assert set(inspect(engine).get_table_names()) == {*Base.metadata.tables, 'alembic_version'}


def test_complete_run_message_transaction(persistence_engine):
    with transaction(persistence_engine) as session:
        user = actor(session)
        run = submission(session,user)
        run_id, thread_id = run.run_id,run.thread_id
    with transaction(persistence_engine) as session:
        repo = UserResources(session,user.scope)
        assert repo.get_run(run_id).input_message_id == repo.list_messages(thread_id).items[0].message_id


def test_actual_schema_and_metadata_match(persistence_engine):
    inspector=inspect(persistence_engine)
    assert len(inspector.get_table_names()) == 17
    assert sum(len(inspector.get_foreign_keys(t)) for t in Base.metadata.tables) >= 30
    assert sum(len(inspector.get_check_constraints(t)) for t in Base.metadata.tables) >= 40
    names={index['name']:index for index in inspector.get_indexes('runs')}
    assert names['uq_run_active_user']['unique'] and names['uq_run_active_thread']['unique']
    assert 'WAITING_INPUT' in names['uq_run_active_user']['dialect_options']['postgresql_where']
    with persistence_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_normalized_username_unique(persistence_engine):
    with transaction(persistence_engine) as session:
        actor(session,' ＦＩＸＴＵＲＥ_ＡＬＩＣＥ ')
    db_reject(persistence_engine,lambda session:actor(session,'fixture_alice'),'23505','uq_users_normalized')


@pytest.mark.parametrize('kind,getter',[
    ('thread','get_thread'),('run','get_run'),('message','get_message'),('trip','get_trip'),
    ('proposal','get_proposal'),('evidence','get_evidence'),('usage','get_usage'),
    ('context','get_context'),('artifact','get_artifact'),
])
def test_two_user_reads_indistinguishable_from_missing(persistence_engine,kind,getter):
    owner,ids=graph(persistence_engine)
    with transaction(persistence_engine) as session:
        other=actor(session)
        repo=UserResources(session,other.scope)
        for value in (ids[kind],uuid4()):
            with pytest.raises(PersistenceError) as error:
                getattr(repo,getter)(value)
            assert (error.value.code,error.value.http_status,str(error.value)) == ('NOT_FOUND',404,'Resource not found')
        assert repo.list_threads().items == [] and repo.list_trips().items == []
        with pytest.raises(PersistenceError):
            repo.list_messages(ids['thread'])
        with pytest.raises(PersistenceError):
            repo.get_trip_revision(ids['trip'],1)
        with pytest.raises(PersistenceError):
            repo.get_session_metadata(owner.digest)


@pytest.mark.parametrize('model,field,target',[
    (Message,'thread_id','thread'),(Message,'run_id','modify'),(Trip,'origin_thread_id','thread'),
    (TripRevision,'source_run_id','run'),(RunEvent,'run_id','run'),
    (Proposal,'source_run_id','modify'),(Evidence,'run_id','run'),(Usage,'run_id','run'),
    (ContextSnapshot,'run_id','run'),(Artifact,'run_id','run'),
])
def test_cross_user_relational_writes_rejected(persistence_engine,model,field,target):
    owner,a=graph(persistence_engine)
    other,b=graph(persistence_engine)
    if model is Proposal:
        # Avoid the other user's existing proposal action masking the owner FK.
        with transaction(persistence_engine) as session:
            end_fixture_run(session,UserResources(session,other.scope).get_run(b['modify']))
            b['modify']=submission(session,other,b['thread'],kind='MODIFY',target_trip_id=b['trip'],base_revision=1).run_id
    source_key={Message:('message_id','message'),Trip:('trip_id','trip'),TripRevision:('revision_id','revision'),
        RunEvent:('event_id','event'),Proposal:('proposal_id','proposal'),Evidence:('evidence_id','evidence'),
        Usage:('usage_id','usage'),ContextSnapshot:('snapshot_id','context'),Artifact:('artifact_id','artifact')}[model]
    if model in (TripRevision,Proposal):
        # Clone immutable snapshots instead of UPDATE (which has a separate guard).
        replacements={source_key[0]:uuid4(),field:b[target]}
        if model is TripRevision:
            replacements['submission_key']='fixture_cross_owner'
            replacements['revision']=2
        db_reject(persistence_engine,lambda s:clone_row(s,model,getattr(model,source_key[0]),a[source_key[1]],replacements),'23503')
    else:
        replacements={field:b[target]}
        # Unique sequence constraints are tested separately; make this negative
        # exercise ownership rather than collide with the target fixture's row.
        if model in (Message,RunEvent): replacements['sequence']=999
        db_reject(persistence_engine,lambda s:s.execute(update(model).where(
            getattr(model,source_key[0])==a[source_key[1]]).values(replacements)),'23503')


@pytest.mark.parametrize('kind', ['context_evidence','context_message','artifact','message_reference','idempotency','run_usage','session'])
def test_cross_user_indirect_and_session_references(persistence_engine,kind):
    owner,a=graph(persistence_engine)
    other,b=graph(persistence_engine)
    def operation(s):
        if kind=='context_evidence': s.execute(update(ContextSnapshot).where(ContextSnapshot.snapshot_id==a['context']).values(evidence_ids=[b['evidence']]))
        elif kind=='context_message': s.execute(update(ContextSnapshot).where(ContextSnapshot.snapshot_id==a['context']).values(message_ids=[b['message']]))
        elif kind=='artifact': s.execute(update(Artifact).where(Artifact.artifact_id==a['artifact']).values(ref_id=b['context']))
        elif kind=='message_reference': s.execute(update(Message).where(Message.message_id==a['message']).values(references_json=[{'kind':'EVIDENCE','id':str(b['evidence']),'revision':None}]))
        elif kind=='idempotency': s.execute(update(IdempotencyRecord).where(IdempotencyRecord.user_id==owner.user_id).values(resource_id=b['run']))
        elif kind=='run_usage': s.execute(update(Run).where(Run.run_id==a['run']).values(usage_ref=b['usage']))
        else: s.execute(update(Run).where(Run.run_id==a['run']).values(session_digest=other.digest))
    db_reject(persistence_engine,operation,'23503')


@pytest.mark.parametrize('model,id_field,key,changed,expected',[
    (Message,'message_id','message',{'sequence':1},'uq_message_sequence'),
    (Message,'message_id','message',{},'uq_message_client'),
    (Usage,'usage_id','usage',{},'uq_usage_attempt'),
    (RunEvent,'event_id','event',{},'uq_event_sequence'),
    (Proposal,'proposal_id','proposal',{},'uq_proposal_action'),
])
def test_real_unique_constraints(persistence_engine,model,id_field,key,changed,expected):
    owner,ids=graph(persistence_engine)
    replacements={id_field:uuid4(),**changed}
    if model is Message and expected=='uq_message_sequence': replacements['client_message_id']=uuid4()
    if model is Message and expected=='uq_message_client': replacements['sequence']=999
    db_reject(persistence_engine,lambda s:clone_row(s,model,getattr(model,id_field),ids[key],replacements),'23505',expected)


def test_idempotency_and_assistant_deduplication(persistence_engine):
    with transaction(persistence_engine) as session:
        user=actor(session)
        repo=UserResources(session,user.scope)
        thread=repo.create_thread('FIXTURE dedupe')
        client,key=uuid4(),uuid4()
        payload={'text':'FIXTURE same input'}
        args=(thread.thread_id,client,key,request_fingerprint(payload),payload['text'],payload,user.digest,1)
        first,replayed=repo.record_run_submission(*args)
        second,replayed=repo.record_run_submission(*args)
        assert replayed and first.run_id==second.run_id
        again,replayed=repo.record_run_submission(thread.thread_id,client,uuid4(),request_fingerprint(payload),payload['text'],payload,user.digest,1)
        assert replayed and again.run_id==first.run_id
        answer,_=repo.append_assistant_message(first.run_id,'final_answer','FIXTURE output')
        same,replayed=repo.append_assistant_message(first.run_id,'final_answer','FIXTURE output')
        assert replayed and same.message_id==answer.message_id
        with pytest.raises(PersistenceError) as error:
            repo.append_assistant_message(first.run_id,'final_answer','changed FIXTURE output')
        assert error.value.code=='IDEMPOTENCY_CONFLICT'
        changed={'text':'FIXTURE different input'}
        with pytest.raises(PersistenceError) as error:
            repo.record_run_submission(thread.thread_id,client,key,request_fingerprint(changed),changed['text'],changed,user.digest,1)
        assert error.value.code=='IDEMPOTENCY_CONFLICT'
        assert len(repo.list_messages(thread.thread_id).items)==2
        assert repo.get_thread(thread.thread_id).requirements_version==1
    db_reject(persistence_engine,lambda s:clone_row(s,Message,Message.message_id,answer.message_id,
        {'message_id':uuid4(),'sequence':999}),'23505','uq_message_emission')
    with transaction(persistence_engine) as session:
        record_id=session.scalar(select(IdempotencyRecord.record_id).where(IdempotencyRecord.user_id==user.user_id).limit(1))
    db_reject(persistence_engine,lambda s:clone_row(s,IdempotencyRecord,IdempotencyRecord.record_id,record_id,{'record_id':uuid4()}),'23505','uq_idempotency_key')


def test_preference_tombstone_compare_and_swap(persistence_engine):
    with transaction(persistence_engine) as session:
        user=actor(session)
        repo=UserResources(session,user.scope)
        assert repo.put_preference('prefer_indoor',True,0).version==1
        repo.delete_preference('prefer_indoor',1)
        repo.delete_preference('prefer_indoor',1)
        repo.delete_preference('prefer_indoor',2)
        assert repo.read_preferences()=={'items':[],'versions':[{'key':'prefer_indoor','version':2,'deleted':True}]}
        with pytest.raises(PersistenceError): repo.put_preference('prefer_indoor',False,0)
        assert repo.put_preference('prefer_indoor',False,2).version==3
        with pytest.raises(PersistenceError): repo.put_preference('prefer_indoor',True,1)
        with pytest.raises(PersistenceError): repo.put_preference('pace','RELAXED',99)


@pytest.mark.parametrize('key,value',[('pace',True),('prefer_indoor','true'),('max_walk_minutes_per_day',1.2),
    ('max_walk_minutes_per_day',721),('dietary_restrictions',['a','a']),('dietary_restrictions',[1])])
def test_preference_value_shape_is_real_database_check(persistence_engine,key,value):
    def op(session):
        user=actor(session)
        UserResources(session,user.scope).put_preference(key,value,0)
    db_reject(persistence_engine,op,'23514','ck_memory_value')


def test_pagination_scoped_and_stable_on_equal_timestamps(persistence_engine):
    with transaction(persistence_engine) as session:
        user=actor(session)
        other=actor(session)
        repo=UserResources(session,user.scope)
        ids={repo.create_thread('FIXTURE page').thread_id for _ in range(5)}
        UserResources(session,other.scope).create_thread('FIXTURE private')
    with transaction(persistence_engine) as session:
        repo=UserResources(session,user.scope)
        first=repo.list_threads(2)
        second=repo.list_threads(2,first.next_cursor)
        third=repo.list_threads(2,second.next_cursor)
        all_ids=[row.thread_id for page in [first,second,third] for row in page.items]
        assert len(all_ids)==len(set(all_ids))==5 and set(all_ids)==ids
        assert third.next_cursor is None
        run=submission(session,user,first.items[0].thread_id)
        for i in range(4): repo.append_assistant_message(run.run_id,f'fixture_{i}','FIXTURE output')
        messages=repo.list_messages(run.thread_id,limit=2)
        follow=repo.list_messages(run.thread_id,messages.next_cursor,limit=3)
        assert [m.sequence for m in messages.items+follow.items]==[1,2,3,4,5]


@pytest.mark.parametrize('case',['input_missing','wrong_thread','wrong_role','dangling_head'])
def test_deferred_cycle_integrity_at_commit(persistence_engine,case):
    user,ids=graph(persistence_engine)
    def operation(session):
        if case=='input_missing': session.execute(update(Run).where(Run.run_id==ids['modify']).values(input_message_id=uuid4()))
        elif case=='wrong_thread':
            thread=UserResources(session,user.scope).create_thread('FIXTURE other thread')
            session.execute(update(Run).where(Run.run_id==ids['modify']).values(thread_id=thread.thread_id))
        elif case=='wrong_role': session.execute(update(Message).where(Message.message_id==ids['message']).values(
            role='assistant',client_message_id=None,request_hash=None,emission_key='fixture_wrong_input'))
        else: session.execute(update(Trip).where(Trip.trip_id==ids['trip']).values(current_revision=99))
        # Deferred graph constraints have not failed yet, but COMMIT must reject.
        session.flush()
    db_reject(persistence_engine,operation,'23503')


def test_failed_transaction_rolls_back_all_writes_and_counters(persistence_engine):
    with transaction(persistence_engine) as session:
        user=actor(session)
        thread=UserResources(session,user.scope).create_thread('FIXTURE rollback')
        thread_id=thread.thread_id
    with pytest.raises(PersistenceError):
        with transaction(persistence_engine) as session:
            run=submission(session,user,thread_id)
            UserResources(session,user.scope).append_event(run.run_id,'run.started',{})
            session.execute(update(Run).where(Run.run_id==run.run_id).values(input_message_id=uuid4()))
    with transaction(persistence_engine) as session:
        repo=UserResources(session,user.scope)
        assert repo.get_thread(thread_id).next_message_sequence==1
        assert repo.get_thread(thread_id).requirements_version==0
        for model in [Run,Message,RunEvent,IdempotencyRecord]:
            assert session.scalar(select(func.count()).select_from(model).where(model.user_id==user.user_id))==0


def test_trip_revision_replay_cas_immutability_and_failed_update_rollback(persistence_engine):
    user,ids=graph(persistence_engine)
    with transaction(persistence_engine) as session:
        repo=UserResources(session,user.scope)
        original=repo.get_trip_revision(ids['trip'],1)
        replay,found=repo.create_trip_revision(ids['thread'],ids['run'],'FIXTURE trip',
            {k:v for k,v in original.itinerary_json.items() if k!='schema_version'},
            {'data_origin':'FIXTURE'},original.evidence_ids)
        assert found and replay.revision_id==original.revision_id
        next_row,found=repo.append_trip_revision(ids['trip'],1,ids['modify'],'fixture_commit',
            {'data_origin':'FIXTURE'},{'data_origin':'FIXTURE'})
        assert next_row.revision==2 and not found
        again,found=repo.append_trip_revision(ids['trip'],1,ids['modify'],'fixture_commit',
            {'data_origin':'FIXTURE'},{'data_origin':'FIXTURE'})
        assert found and again.revision_id==next_row.revision_id
        with pytest.raises(PersistenceError) as error:
            repo.append_trip_revision(ids['trip'],1,ids['modify'],'fixture_other',{}, {})
        assert error.value.code=='REVISION_CONFLICT'
    db_reject(persistence_engine,lambda s:s.execute(update(TripRevision).where(TripRevision.revision_id==ids['revision']).values(report_json=snapshot({'changed':True}))),'23514','ck_revision_immutable')
    db_reject(persistence_engine,lambda s:s.execute(update(Proposal).where(Proposal.proposal_id==ids['proposal']).values(content_hash='c'*64)),'23514','ck_proposal_immutable')
    with pytest.raises(PersistenceError):
        with transaction(persistence_engine) as session:
            # Missing source run rejects before a new head is published.
            UserResources(session,user.scope).append_trip_revision(ids['trip'],2,uuid4(),'fixture_missing',{}, {})
    with transaction(persistence_engine) as session:
        assert UserResources(session,user.scope).get_trip(ids['trip']).current_revision==2
        assert session.scalar(select(func.count()).select_from(TripRevision).where(TripRevision.trip_id==ids['trip']))==2


@pytest.mark.parametrize('payload',[
    {'cost':{'amount_minor':1.2,'status':'KNOWN'}},
    {'cost':{'amount_minor':-1,'status':'ESTIMATED'}},
    {'cost':{'amount_minor':0,'status':'UNKNOWN'}},
    {'cost':{'amount_minor':None,'status':'KNOWN'}},
    {'password':'FIXTURE_MUST_NOT_BE_PERSISTED'},
])
def test_snapshot_amount_and_credential_checks_in_postgres(persistence_engine,payload):
    user,ids=graph(persistence_engine)
    payload=snapshot(payload)
    db_reject(persistence_engine,lambda s:s.execute(text('UPDATE runs SET request_json=CAST(:payload AS jsonb) WHERE run_id=:run'),
        {'payload':json.dumps(payload),'run':ids['run']}),'23514')


def test_integer_unknown_cost_timezone_and_original_fixture_roundtrip(persistence_engine):
    examples=json.loads((ROOT/'contracts/fixtures/p0-cases.json').read_text(encoding='utf-8'))['examples']
    fixture={row['id']:row['value'] for row in examples}
    with transaction(persistence_engine) as session:
        user=actor(session)
        repo=UserResources(session,user.scope)
        run=submission(session,user)
        # Insert the fixture's referenced evidence under this test user, remapping IDs in a copy.
        mapping={}
        for item in examples:
            if item['schema']=='Evidence' and item['valid']:
                evidence=repo.record_evidence(run.run_id,'WEB','fixture',datetime.now(timezone.utc),datetime.now(timezone.utc)+timedelta(days=1),'FIXTURE',{'notice':'FIXTURE reference'})
                mapping[item['value']['evidence_id']]=str(evidence.evidence_id)
        serialized=json.dumps(fixture['itinerary'])
        for old,new in mapping.items(): serialized=serialized.replace(old,new)
        itinerary=json.loads(serialized)
        row,_=repo.create_trip_revision(run.thread_id,run.run_id,'FIXTURE exact amount/time',itinerary,fixture['verification_report'],[UUID(v) for v in mapping.values()])
        when=datetime(2026,11,2,10,tzinfo=timezone(timedelta(hours=8)))
        usage=repo.record_usage(run.run_id,uuid4(),'MODEL','fixture','UNKNOWN',1,when)
        revision_id,usage_id=row.revision_id,usage.usage_id
    with transaction(persistence_engine) as session:
        row=session.get(TripRevision,revision_id)
        usage=UserResources(session,user.scope).get_usage(usage_id)
        assert row.itinerary_json['cost_summary']['estimated_minor']==39000
        assert type(row.itinerary_json['requirements']['budget']['amount_minor']) is int
        assert row.itinerary_json['days'][0]['stops'][0]['start_at'].endswith('+08:00')
        assert fixture['unknown_cost']['amount_minor'] is None
        assert usage.estimated_cost_minor is None and usage.input_tokens is None
        assert usage.started_at==when and usage.started_at.utcoffset()==timedelta(0)
        assert TypeAdapter(datetime).dump_python(usage.started_at,mode='json').endswith('Z')
    with pytest.raises(PersistenceError) as error:
        with transaction(persistence_engine) as session:
            repo=UserResources(session,user.scope)
            repo.record_usage(run.run_id,uuid4(),'MODEL','fixture','UNKNOWN',1,datetime.now())
    assert error.value.code=='INVALID_REQUEST' and error.value.http_status==422
    with pytest.raises(PersistenceError) as error:
        with transaction(persistence_engine) as session:
            UserResources(session,user.scope).record_usage(run.run_id,uuid4(),'MODEL','fixture','SUCCEEDED',1,when,estimated_cost_minor=1.5)
    assert error.value.code=='INVALID_REQUEST' and error.value.http_status==422


def test_independent_connections_allocate_message_and_event_sequences(persistence_engine):
    user,ids=graph(persistence_engine)
    operations=[lambda s,i=i:UserResources(s,user.scope).append_assistant_message(ids['modify'],f'fixture_race_{i}','FIXTURE')[0].sequence for i in range(2)]
    results=race(persistence_engine,'message_sequence',operations)
    assert all(row['result']=='OK' for row in results)
    assert len({row['value'] for row in results})==2
    results=race(persistence_engine,'event_sequence',[lambda s:UserResources(s,user.scope).append_event(ids['modify'],'stage.changed',{'stage':'ACCEPTED'}).sequence]*2)
    assert sorted(row['value'] for row in results)==[1,2]


@pytest.mark.parametrize('same_thread',[True,False])
def test_independent_connections_active_run_exclusion(persistence_engine,same_thread):
    with transaction(persistence_engine) as session:
        user=actor(session)
        repo=UserResources(session,user.scope)
        t1=repo.create_thread('FIXTURE race 1').thread_id
        t2=t1 if same_thread else repo.create_thread('FIXTURE race 2').thread_id
    results=race(persistence_engine,'active_run_same_thread' if same_thread else 'active_run_same_user',
        [lambda s,t=t: str(submission(s,user,t).run_id) for t in [t1,t2]])
    assert sorted(row['result'] for row in results)==['OK','RUN_CONFLICT']
    with transaction(persistence_engine) as session:
        assert session.scalar(select(func.count()).select_from(Run).where(Run.user_id==user.user_id))==1
        assert session.scalar(select(func.count()).select_from(Message).where(Message.user_id==user.user_id))==1


@pytest.mark.parametrize('same_payload',[True,False])
def test_independent_connections_same_idempotency_key(persistence_engine,same_payload):
    with transaction(persistence_engine) as session:
        user=actor(session)
        thread=UserResources(session,user.scope).create_thread('FIXTURE same key race').thread_id
    client,key=uuid4(),uuid4()
    def operation(s,content):
        payload={'text':content}
        run,replay=UserResources(s,user.scope).record_run_submission(thread,client,key,request_fingerprint(payload),payload['text'],payload,user.digest,1)
        return str(run.run_id)
    contents=['FIXTURE identical request', 'FIXTURE identical request' if same_payload else 'FIXTURE conflicting request']
    results=race(persistence_engine,'same_idempotency_key' if same_payload else 'conflicting_idempotency_key',[
        lambda s,content=content:operation(s,content) for content in contents])
    if same_payload:
        assert all(row['result']=='OK' for row in results)
        assert len({row['value'] for row in results})==1
    else:
        assert sorted(row['result'] for row in results)==['IDEMPOTENCY_CONFLICT','OK']


def test_independent_connections_preference_cas(persistence_engine):
    with transaction(persistence_engine) as session:
        user=actor(session)
        UserResources(session,user.scope).put_preference('pace','BALANCED',0)
    results=race(persistence_engine,'preference_compare_and_swap',[
        lambda s,v=v:UserResources(s,user.scope).put_preference('pace',v,1).version for v in ['RELAXED','COMPACT']])
    assert sorted(row['result'] for row in results)==['OK','PREFERENCE_CONFLICT']


def test_independent_connections_trip_revision_cas(persistence_engine):
    user,ids=graph(persistence_engine)
    with transaction(persistence_engine) as session:
        existing=UserResources(session,user.scope).get_run(ids['modify'])
        end_fixture_run(session,existing)
        second=submission(session,user,ids['thread'],kind='MODIFY',target_trip_id=ids['trip'],base_revision=1)
        end_fixture_run(session,second)
    results=race(persistence_engine,'trip_revision_compare_and_swap',[
        lambda s,r=r:UserResources(s,user.scope).append_trip_revision(ids['trip'],1,r,'fixture_cas',{'data_origin':'FIXTURE'},{'data_origin':'FIXTURE'})[0].revision
        for r in [ids['modify'],second.run_id]])
    assert sorted(row['result'] for row in results)==['OK','REVISION_CONFLICT']
    with transaction(persistence_engine) as session:
        assert UserResources(session,user.scope).get_trip(ids['trip']).current_revision==2
        assert session.scalar(select(func.count()).select_from(TripRevision).where(TripRevision.trip_id==ids['trip']))==2


def test_scoped_writes_cannot_target_other_user_resources(persistence_engine):
    owner,a=graph(persistence_engine)
    other,b=graph(persistence_engine)
    with transaction(persistence_engine) as session:
        repo=UserResources(session,other.scope)
        for operation in [
            lambda:repo.append_assistant_message(a['run'],'bad','FIXTURE'),
            lambda:repo.append_event(a['run'],'run.started',{}),
            lambda:repo.append_trip_revision(a['trip'],1,b['modify'],'bad',{},{}),
            lambda:submission(session,other,a['thread']),
            lambda:repo.record_evidence(a['run'],'FIXTURE','fixture',datetime.now(timezone.utc),None,'FIXTURE',{}),
        ]:
            with pytest.raises(PersistenceError) as error: operation()
            assert error.value.code=='NOT_FOUND' and error.value.http_status==404


def test_revision_submission_uniqueness_and_rollback_after_head_cas(persistence_engine):
    user,ids=graph(persistence_engine)
    db_reject(persistence_engine,lambda s:clone_row(s,TripRevision,TripRevision.revision_id,ids['revision'],
        {'revision_id':uuid4(),'revision':2}),'23505','uq_revision_submission')
    with transaction(persistence_engine) as session:
        repo=UserResources(session,user.scope)
        # Counter update and revision insert occur before the CHECK failure.
        assert repo.get_trip(ids['trip']).current_revision==1
    with pytest.raises(PersistenceError) as error:
        with transaction(persistence_engine) as session:
            UserResources(session,user.scope).append_trip_revision(ids['trip'],1,ids['modify'],
                'fixture_rollback_after_cas',{'cost':{'amount_minor':1.5,'status':'KNOWN'}},{})
    assert error.value.constraint=='ck_revision_itinerary'
    with transaction(persistence_engine) as session:
        assert UserResources(session,user.scope).get_trip(ids['trip']).current_revision==1
        assert session.scalar(select(func.count()).select_from(TripRevision).where(TripRevision.trip_id==ids['trip']))==1


def test_unknown_evidence_expiry_preserved(persistence_engine):
    with transaction(persistence_engine) as session:
        user=actor(session)
        run=submission(session,user)
        record=UserResources(session,user.scope).record_evidence(run.run_id,'FIXTURE','fixture',datetime.now(timezone.utc),None,'FIXTURE',{})
        evidence_id=record.evidence_id
    with transaction(persistence_engine) as session:
        assert UserResources(session,user.scope).get_evidence(evidence_id).expires_at is None


def test_p0_reserved_waiting_input_rejected(persistence_engine):
    user,ids=graph(persistence_engine)
    # Both P0 status and outcome CHECKs reject this reserved state; PostgreSQL
    # evaluates the outcome CHECK first. The rejected status/SQLSTATE stay exact.
    db_reject(persistence_engine,lambda s:s.execute(update(Run).where(Run.run_id==ids['modify']).values(status='WAITING_INPUT')),'23514','ck_run_outcome')


def test_same_user_cross_run_artifact_and_unknown_reference_rejected(persistence_engine):
    user,ids=graph(persistence_engine)
    db_reject(persistence_engine,lambda s:s.execute(update(Artifact).where(Artifact.artifact_id==ids['artifact']).values(run_id=ids['modify'])),'23503','fk_reference_owner')
    db_reject(persistence_engine,lambda s:s.execute(update(ContextSnapshot).where(ContextSnapshot.snapshot_id==ids['context']).values(evidence_ids=[uuid4()])),'23503','fk_reference_owner')


@pytest.mark.parametrize('embedded',[False,True])
def test_revision_foreign_evidence_rolls_back_head(persistence_engine,embedded):
    owner,a=graph(persistence_engine)
    other,b=graph(persistence_engine)
    itinerary={'evidence_ids':[str(b['evidence'])]} if embedded else {}
    ids=[] if embedded else [b['evidence']]
    db_reject(persistence_engine,lambda s:UserResources(s,owner.scope).append_trip_revision(
        a['trip'],1,a['modify'],'fixture_wrong_evidence',itinerary,{},ids),'23503','fk_reference_owner')
    with transaction(persistence_engine) as session:
        assert UserResources(session,owner.scope).get_trip(a['trip']).current_revision==1


@pytest.mark.parametrize('existing_other_user',[False,True])
def test_deferred_reference_missing_and_foreign_have_same_safe_error(persistence_engine,existing_other_user):
    owner,a=graph(persistence_engine)
    other,b=graph(persistence_engine)
    reference=b['evidence'] if existing_other_user else uuid4()
    with pytest.raises(PersistenceError) as error:
        with transaction(persistence_engine) as session:
            UserResources(session,owner.scope).record_context(a['run'],'fixture','test','test',[],
                [reference],{},12000,'f'*64,{'data_origin':'FIXTURE'})
    assert (error.value.code,error.value.http_status,str(error.value))==('NOT_FOUND',404,'Resource not found')
