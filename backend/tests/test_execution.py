"""Real PG/Redis and loopback HTTP. No paid/external service in pytest."""
import asyncio
import copy
from dataclasses import replace
from datetime import datetime,timedelta,timezone
import json
import time
from uuid import uuid4

import pytest
from redis import Redis
from sqlalchemy import select,func,text

from app.auth.service import AuthError,AuthService
from app.config import load_settings
from app.execution.contracts import ExecutionRejected,Policy
from app.execution.executor import ToolExecutor
from app.persistence.database import transaction
from app.persistence.models import AuthSession,Evidence,Run,Usage
from app.providers.adapters import Amap,StructuredChat,Tavily
from app.providers.domain_facts import route_facts,opening_unknown
from tests.persistence_support import Actor,submission,end_fixture_run
from tests.provider_stub import server
from tests.test_auth import redis_acl
from tests.test_providers import Answer,KEY

EXECUTION_RESULTS=[]


def run(coro): return asyncio.run(coro)


@pytest.fixture
def execution_env(persistence_engine):
    settings=load_settings().model_copy(update={'app_env':'test','database_url':load_settings().database_url.__class__(persistence_engine.url.render_as_string(hide_password=False))})
    auth=AuthService(settings)
    prefix='tm:test:p006_'+uuid4().hex+':'
    auth.prefix=auth.limits.prefix=prefix
    def actor():
        username='fixture_'+uuid4().hex[:12];password='FIXTURE authenticated execution password'
        auth.register(username,password)
        principal,_=auth.login(username,password,'198.51.100.81')
        with transaction(auth.engine) as session:
            row=submission(session,Actor(principal.user_id,principal.session_digest),content='FIXTURE internal P0-06 context')
            run_id=row.run_id
        return principal,run_id
    principal,run_id=actor()
    with server() as stub:
        def executor(policy=None,auth_override=None):
            web=Tavily(KEY,base_url=stub.url,fixture=True);amap=Amap(KEY,base_url=stub.url,fixture=True)
            model=StructuredChat(KEY,stub.url,'fixture-structured',fixture=True)
            async def resolver(host): return ['93.184.216.34']
            return ToolExecutor(auth_override or auth,dict(model=model,search_web_guides=web,extract_web_content=web,search_places=amap,get_place_details=amap,get_route=amap),policy=policy,resolver=resolver)
        try: yield auth,principal,run_id,stub,executor,actor
        finally:
            keys=list(auth.redis.scan_iter(match=prefix+'*'))
            if keys: auth.redis.delete(*keys)
            assert not list(auth.redis.scan_iter(match=prefix+'*'))
            EXECUTION_RESULTS.append({'redis_namespace':prefix,'cleanup':'PASS'})
            auth.close()


def rows(auth,run_id):
    with transaction(auth.engine) as s: return list(s.scalars(select(Usage).where(Usage.run_id==run_id).order_by(Usage.created_at,Usage.usage_id)))


def test_real_chain_cache_evidence_scope_and_route_mapping(execution_env):
    auth,principal,run_id,stub,factory,actor=execution_env
    async def scenario():
        async with factory() as ex:
            ctx=ex.bind(principal,run_id)
            first=await ex.execute(ctx,'search_places',{'query':'杭州测试'})
            cached=await ex.execute(ctx,'search_places',{'query':'杭州测试'})
            assert first.evidence_id!=cached.evidence_id and first.observed_at==cached.observed_at and first.expires_at==cached.expires_at
            assert len(stub.requests)==1
            details=await ex.execute(ctx,'get_place_details',{'place_id':'BTESTA'})
            assert details.data['items'][0]['opening'] is None and details.data['items'][0]['price_minor'] is None
            result=await ex.execute(ctx,'get_route',{'from_place_id':'BTESTA','to_place_id':'BTESTB','mode':'walk','date':'2026-11-02'})
            facts=route_facts(result,{'provider':'amap','place_id':'BTESTA'},{'provider':'amap','place_id':'BTESTB'},'2026-11-02',data_origin='FIXTURE')
            assert facts.routes[0].status=='KNOWN' and facts.routes[0].duration_minutes==20
            assert ex.ledger.domain_facts(ctx,result.evidence_id,'2026-11-02').routes[0].duration_minutes==20
            from jsonschema import Draft202012Validator,FormatChecker
            from pathlib import Path
            schema=json.loads((Path(__file__).resolve().parents[2]/'contracts/p0.schema.json').read_text(encoding='utf-8'))
            for name,value in [('ToolResult',result.model_dump(mode='json')),('Evidence',ex.ledger.evidence(ctx,result.evidence_id).model_dump(mode='json'))]:
                Draft202012Validator({'$ref':'#/$defs/'+name,'$defs':schema['$defs']},format_checker=FormatChecker()).validate(value)
            unknown=opening_unknown(details,{'provider':'amap','place_id':'BTESTA'},'2026-11-02',data_origin='FIXTURE')
            assert unknown.openings[0].status=='UNKNOWN'
            before=len(stub.requests)
            other,other_run=actor();foreign=ex.bind(other,other_run)
            with pytest.raises(ExecutionRejected): await ex.execute(foreign,'get_place_details',{'place_id':'BTESTA'})
            assert len(stub.requests)==before
    run(scenario())
    assert [r.dispatch_kind for r in rows(auth,run_id)].count('CACHE')==1
    assert sum(r.dispatch_kind=='OUTBOUND' for r in rows(auth,run_id))==3


def test_context_forgery_and_cross_user_run_rejected(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    async def scenario():
        async with factory() as ex:
            ctx=ex.bind(p,r);other,other_run=actor()
            with pytest.raises(ExecutionRejected): ex.bind(other,r)
            for forged in [replace(ctx,run_id=other_run),replace(ctx,deadline=ctx.deadline+timedelta(days=1)),replace(ctx,allowed=('unsafe',))]:
                with pytest.raises(ExecutionRejected): await ex.execute(forged,'search_web_guides',{'query':'x'})
            assert not stub.requests
    run(scenario())


def test_single_flight_and_cache_separate_audit(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args): time.sleep(.12);return stub.respond(*args)
    stub.handler=handler
    async def scenario():
        async with factory() as ex:
            ctx=ex.bind(p,r)
            one,two=await asyncio.gather(ex.execute(ctx,'search_web_guides',{'query':'same'}),ex.execute(ctx,'search_web_guides',{'query':'same'}))
            assert len(stub.requests)==1 and one.observed_at==two.observed_at
            assert one.evidence_id!=two.evidence_id
    run(scenario())
    modes=[row.dispatch_kind for row in rows(auth,r)]
    assert sorted(modes)==['COALESCED','OUTBOUND']
    assert all(row.audit_json['evidence_id'] for row in rows(auth,r))


def test_coalesced_model_does_not_double_report_provider_usage(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args):time.sleep(.1);return stub.respond(*args)
    stub.handler=handler
    async def scenario():
        async with factory() as ex:
            ctx=ex.bind(p,r)
            results=await asyncio.gather(ex.model(ctx,'same private input',Answer),ex.model(ctx,'same private input',Answer))
            assert len(stub.requests)==1
            actual=next(x for x in results if x.dispatch_kind=='OUTBOUND')
            reused=next(x for x in results if x.dispatch_kind=='COALESCED')
            assert actual.input_tokens==12 and actual.output_tokens==8
            assert reused.input_tokens is None and reused.output_tokens is None and reused.candidate==actual.candidate
    run(scenario())
    assert sum(x.input_tokens or 0 for x in rows(auth,r))==12


def test_coalesced_provider_failure_is_not_a_successful_result(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args):time.sleep(.1);return 401,{},{}
    stub.handler=handler
    async def scenario():
        async with factory() as ex:
            ctx=ex.bind(p,r)
            results=await asyncio.gather(*[ex.execute(ctx,'search_web_guides',{'query':'same error'}) for _ in range(2)])
            assert all(x.status=='error' for x in results) and len(stub.requests)==1
    run(scenario())
    assert all(x.status=='FAILED' and x.audit_json['accepted'] is False for x in rows(auth,r))


def test_independent_executors_pg_budget_not_overspent(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    other_auth=AuthService(auth.settings);other_auth.prefix=other_auth.limits.prefix=auth.prefix
    with auth.engine.connect() as a,other_auth.engine.connect() as b:
        first_pid=a.scalar(text('SELECT pg_backend_pid()'));second_pid=b.scalar(text('SELECT pg_backend_pid()'))
        assert first_pid!=second_pid
    async def scenario():
        async with factory(Policy(search=1)) as a,factory(Policy(search=1),other_auth) as b:
            results=await asyncio.gather(a.execute(a.bind(p,r),'search_web_guides',{'query':'one'}),b.execute(b.bind(p,r),'search_web_guides',{'query':'two'}),return_exceptions=True)
            assert sum(isinstance(x,ExecutionRejected) and x.code=='BUDGET_EXHAUSTED' for x in results)==1
            assert len(stub.requests)==1
    try:run(scenario())
    finally:other_auth.close()
    EXECUTION_RESULTS.append({'scenario':'independent_budget','backend_pids':[first_pid,second_pid],'outbound':len(stub.requests),'cleanup':'PASS'})
    assert len(rows(auth,r))==1


@pytest.mark.parametrize('status,expected_calls',[(429,2),(503,2),(401,1)])
def test_retry_count_and_retry_after_real_transport(execution_env,status,expected_calls):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args):
        if len(stub.requests)==1:return status,{}, {'Retry-After':'0.01'}
        return stub.respond(*args)
    stub.handler=handler
    async def scenario():
        async with factory() as ex:
            result=await ex.execute(ex.bind(p,r),'search_web_guides',{'query':'retry'})
            assert result.status==('error' if status==401 else 'hit')
            assert len(stub.requests)==expected_calls
    run(scenario())
    assert len(rows(auth,r))==expected_calls
    assert all(row.dispatch_kind=='OUTBOUND' for row in rows(auth,r))
    if status==401:assert rows(auth,r)[0].audit_json['accepted'] is False


def test_retry_reserves_again_and_cannot_exceed_budget(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    stub.handler=lambda *args:(503,{}, {})
    async def scenario():
        async with factory(Policy(search=1)) as ex:
            with pytest.raises(ExecutionRejected) as error: await ex.execute(ex.bind(p,r),'search_web_guides',{'query':'retry'})
            assert error.value.code=='BUDGET_EXHAUSTED' and len(stub.requests)==1
    run(scenario());assert len(rows(auth,r))==1


@pytest.mark.parametrize('action',['cancel','revoke'])
def test_late_result_rejected_but_usage_kept(execution_env,action):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args): stub.release.wait(3);return stub.respond(*args)
    stub.handler=handler
    async def scenario():
        async with factory() as ex:
            task=asyncio.create_task(ex.execute(ex.bind(p,r),'search_web_guides',{'query':'late'}))
            assert await asyncio.to_thread(stub.started.wait,2)
            with transaction(auth.engine) as s:
                if action=='cancel': s.get(Run,r).status='CANCEL_REQUESTED'
                else: s.get(AuthSession,p.session_digest).revoked_at=datetime.now(timezone.utc)
            stub.release.set()
            with pytest.raises((ExecutionRejected,AuthError)): await task
    run(scenario())
    usage=rows(auth,r);assert len(usage)==1 and usage[0].audit_json['accepted'] is False and usage[0].audit_json['sent'] is True
    with transaction(auth.engine) as s: assert s.scalar(select(func.count()).select_from(Evidence).where(Evidence.run_id==r))==0


def test_model_usage_unknown_keeps_reservation(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args):
        status,data,h=stub.respond(*args);data.pop('usage');return status,data,h
    stub.handler=handler
    async def scenario():
        async with factory(Policy(output_tokens=4096)) as ex:
            ctx=ex.bind(p,r);result=await ex.model(ctx,'Private text',Answer)
            assert result.input_tokens is None and result.output_tokens is None and result.provenance=='MODEL_UNVERIFIED'
            with pytest.raises(ExecutionRejected): await ex.model(ctx,'Second private text',Answer)
    run(scenario())
    usage=rows(auth,r);assert len(usage)==1 and usage[0].status=='PARTIAL' and usage[0].reserved_output_tokens==4096
    assert usage[0].input_tokens is None and usage[0].estimated_cost_minor is None


def test_model_known_usage_settlement_and_no_fact_evidence(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    async def scenario():
        async with factory() as ex:
            result=await ex.model(ex.bind(p,r),'private test prompt',Answer)
            assert result.candidate=={'answer':'FIXTURE'} and result.input_tokens==12
    run(scenario())
    usage=rows(auth,r)[0];assert usage.input_tokens==12 and usage.output_tokens==8 and usage.status=='SUCCEEDED'
    assert 'private test prompt' not in json.dumps(usage.audit_json)
    with transaction(auth.engine) as s: assert s.scalar(select(func.count()).select_from(Evidence).where(Evidence.run_id==r))==0


def test_invalid_model_output_is_not_accepted_but_actual_tokens_are_kept(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args):
        status,data,h=stub.respond(*args);data['choices'][0]['finish_reason']='length';return status,data,h
    stub.handler=handler
    async def scenario():
        async with factory() as ex:
            result=await ex.model(ex.bind(p,r),'FIXTURE short output',Answer)
            assert result.status=='error' and result.error.message=='MODEL_TRUNCATED_OR_INCOMPLETE'
    run(scenario())
    row=rows(auth,r)[0]
    assert row.status=='FAILED' and row.audit_json['accepted'] is False and row.input_tokens==12 and row.output_tokens==8


def test_timeout_unknown_and_no_new_call_after_cancel(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args): time.sleep(.2);return stub.respond(*args)
    stub.handler=handler
    async def scenario():
        async with factory(Policy(attempts=1,tool_timeout=.04)) as ex:
            ctx=ex.bind(p,r);result=await ex.execute(ctx,'search_web_guides',{'query':'slow'})
            assert result.error.code=='TIMEOUT'
            with transaction(auth.engine) as s:s.get(Run,r).status='CANCEL_REQUESTED'
            with pytest.raises(ExecutionRejected): await ex.execute(ctx,'search_web_guides',{'query':'new'})
            assert len(stub.requests)==1
    run(scenario());assert rows(auth,r)[0].status=='UNKNOWN'


def test_cache_expiry_not_refreshed_and_expired_requeries(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    async def scenario():
        async with factory() as ex:
            ctx=ex.bind(p,r);first=await ex.execute(ctx,'search_web_guides',{'query':'expiry'})
            key=next(auth.redis.scan_iter(match=ex.prefix+'*'));snapshot=json.loads(auth.redis.get(key))
            snapshot['expires_at']=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat();auth.redis.set(key,json.dumps(snapshot),ex=30)
            second=await ex.execute(ctx,'search_web_guides',{'query':'expiry'})
            assert len(stub.requests)==2 and second.observed_at>=first.observed_at
    run(scenario())


@pytest.mark.parametrize('command',['GET','SET'])
def test_cache_only_acl_failure_degrades_once(execution_env,command):
    auth,p,r,stub,factory,actor=execution_env
    # Redis 7 ACL key+command selectors permit Session GET/refresh but deny
    # tool-cache GET/SET. This is an actual server-side ACL, not a mocked Redis.
    import secrets
    from sqlalchemy.engine import make_url
    name='p006_'+uuid4().hex;secret=secrets.token_urlsafe(24)
    root=auth.redis
    root.execute_command('ACL','SETUSER',name,'on','>'+secret,'resetkeys','-@all',
        '(+@all ~'+auth.prefix+'session:*)','(+@all ~'+auth.prefix+'ratelimit:*)',
        '(+@all -'+command.lower()+' ~'+auth.prefix+'tool_cache:*)')
    url=make_url(auth.settings.redis_url.get_secret_value()).set(username=name,password=secret)
    limited=Redis.from_url(url.render_as_string(hide_password=False),decode_responses=True)
    auth.redis=limited;auth.limits.redis=limited
    async def scenario():
        async with factory(Policy(search=1)) as ex:
            result=await ex.execute(ex.bind(p,r),'search_web_guides',{'query':'cache acl'})
            assert result.status=='hit' and len(stub.requests)==1
            with pytest.raises(ExecutionRejected): await ex.execute(ex.bind(p,r),'search_web_guides',{'query':'cache acl'})
            assert len(stub.requests)==1
    try:run(scenario())
    finally:auth.redis=root;auth.limits.redis=root;limited.close();root.acl_deluser(name)
    assert rows(auth,r)[0].audit_json['cache_failure'] is True


def test_session_dependency_failure_does_not_bypass_auth(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    async def scenario():
        async with factory() as ex:
            ctx=ex.bind(p,r)
            with redis_acl(auth,'get'):
                with pytest.raises(Exception): await ex.execute(ctx,'search_web_guides',{'query':'x'})
            assert not stub.requests
    run(scenario())


def test_inflight_wait_bounded_and_deadline_prevents_dispatch(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args):time.sleep(.12);return stub.respond(*args)
    stub.handler=handler
    async def scenario():
        async with factory(Policy(wait_timeout=.03)) as ex:
            ctx=ex.bind(p,r)
            first=asyncio.create_task(ex.execute(ctx,'search_web_guides',{'query':'same'}))
            await asyncio.sleep(.02)
            with pytest.raises(ExecutionRejected) as error:await ex.execute(ctx,'search_web_guides',{'query':'same'})
            assert error.value.code=='INFLIGHT_TIMEOUT'
            assert (await first).status=='hit'
            ex.ledger.clock=lambda:ctx.deadline+timedelta(seconds=1)
            with pytest.raises(ExecutionRejected):await ex.execute(ctx,'search_web_guides',{'query':'deadline'})
    run(scenario());assert len(stub.requests)==1
    rejected=[x for x in rows(auth,r) if x.dispatch_kind=='REJECTED']
    assert len(rejected)==1 and rejected[0].audit_json['sent'] is False


def test_network_concurrency_is_bounded(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    import threading
    lock=threading.Lock();active=0;peak=0
    def handler(*args):
        nonlocal active,peak
        with lock:active+=1;peak=max(peak,active)
        try:time.sleep(.06);return stub.respond(*args)
        finally:
            with lock:active-=1
    stub.handler=handler
    async def scenario():
        async with factory(Policy(concurrency=1)) as ex:
            ctx=ex.bind(p,r)
            result=await asyncio.gather(*[ex.execute(ctx,'search_web_guides',{'query':str(i)}) for i in range(3)])
            assert all(x.status=='hit' for x in result)
    run(scenario());assert peak==1 and len(stub.requests)==3


def test_cancelled_outbound_model_retains_unknown_reservation(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    def handler(*args):stub.release.wait(2);return stub.respond(*args)
    stub.handler=handler
    async def scenario():
        async with factory(Policy(output_tokens=4096)) as ex:
            ctx=ex.bind(p,r);task=asyncio.create_task(ex.model(ctx,'FIXTURE cancel',Answer))
            assert await asyncio.to_thread(stub.started.wait,2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):await task
            with pytest.raises(ExecutionRejected):await ex.model(ctx,'FIXTURE next',Answer)
            stub.release.set()
    run(scenario())
    row=rows(auth,r)[0]
    assert row.status=='UNKNOWN' and row.output_tokens is None and row.reserved_output_tokens==4096 and len(stub.requests)==1


def test_cache_isolated_across_users_and_rebound_for_new_run(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    async def scenario():
        async with factory() as ex:
            first=await ex.execute(ex.bind(p,r),'search_web_guides',{'query':'private'})
            other,other_run=actor()
            second=await ex.execute(ex.bind(other,other_run),'search_web_guides',{'query':'private'})
            assert len(stub.requests)==2 and first.evidence_id!=second.evidence_id
            with transaction(auth.engine) as s:
                end_fixture_run(s,s.get(Run,r))
                next_run=submission(s,Actor(p.user_id,p.session_digest)).run_id
            cached=await ex.execute(ex.bind(p,next_run),'search_web_guides',{'query':'private'})
            assert len(stub.requests)==2 and cached.evidence_id!=first.evidence_id and cached.observed_at==first.observed_at
            with transaction(auth.engine) as s:
                assert s.get(Evidence,cached.evidence_id).run_id==next_run
                assert s.get(Evidence,second.evidence_id).user_id==other.user_id
    run(scenario())


def test_pg_dependency_unavailable_cannot_dispatch(execution_env):
    auth,p,r,stub,factory,actor=execution_env
    from app.persistence.database import make_engine,PersistenceError
    async def scenario():
        async with factory() as ex:
            ctx=ex.bind(p,r);original=auth.engine
            broken=make_engine(auth.settings.model_copy(update={'database_url':auth.settings.database_url.__class__(original.url.set(port=1).render_as_string(hide_password=False))}))
            auth.engine=broken
            try:
                with pytest.raises(PersistenceError):await ex.execute(ctx,'search_web_guides',{'query':'no database'})
            finally:auth.engine=original;broken.dispose()
            assert not stub.requests
    run(scenario())


def test_0003_to_0004_preserves_existing_usage_and_installs_reservations():
    from tests.persistence_support import isolated_database,actor as factory_user
    # Migration-only privileged FIXTURE; never passed to the execution service.
    usage_id=uuid4()
    def seed(engine):
        with transaction(engine) as s:
            actor=factory_user(s);request=submission(s,actor)
            s.execute(text('INSERT INTO usage_records(usage_id,user_id,run_id,invocation_id,kind,provider,status,attempt,started_at) VALUES (:id,:user,:run,:inv,:kind,:provider,:status,1,now())'),
                {'id':usage_id,'user':actor.user_id,'run':request.run_id,'inv':uuid4(),'kind':'fixture','provider':'fixture','status':'UNKNOWN'})
    with isolated_database(incremental='0003_run_result_source',before_upgrade=seed) as engine:
        with transaction(engine) as s:
            row=s.get(Usage,usage_id)
            assert row.status=='UNKNOWN' and row.dispatch_kind=='LEGACY' and row.input_tokens is None
            assert row.reserved_input_tokens==row.reserved_output_tokens==0 and row.audit_json is None
            assert s.scalar(text('SELECT version_num FROM alembic_version'))=='0005_planning_execution_guard'
