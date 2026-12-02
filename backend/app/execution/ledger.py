"""Short authorized PG boundaries; never hold a transaction across HTTP."""
import hashlib
import hmac
import json
import secrets
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
from uuid import uuid4

from sqlalchemy import select
from redis.exceptions import RedisError
from app.execution.contracts import ExecutionContext, ExecutionRejected, GROUP
from app.persistence.database import transaction
from app.persistence.models import Run, Usage, Evidence, User
from app.persistence.types import snapshot
from app.providers.security import scoped_place


def utcnow(): return datetime.now(timezone.utc)
def canonical(value): return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False)
def sha(value): return hashlib.sha256(canonical(value).encode()).hexdigest()


class Ledger:
    def __init__(self,auth,policy,allowed,*,clock=utcnow,boundary=None):
        self.auth,self.policy,self.allowed,self.clock=auth,policy,tuple(sorted(allowed)),clock
        self.boundary=boundary
        self.secret=secrets.token_bytes(32)

    @contextmanager
    def authorized(self,principal):
        try:
            with self.auth.authorized_transaction(principal) as boundary:yield boundary
        except RedisError:raise ExecutionRejected('DEPENDENCY_UNAVAILABLE') from None

    def _stamp(self,principal,run_id,deadline,allowed):
        return hmac.new(self.secret,canonical([str(principal.user_id),principal.auth_version,principal.session_digest,
            principal.csrf_token,str(run_id),deadline.isoformat(),allowed]).encode(),hashlib.sha256).hexdigest()

    def bind(self,principal,run_id):
        with self.authorized(principal) as (s,*_):
            run=s.scalar(select(Run).where(Run.run_id==run_id,Run.user_id==principal.user_id).with_for_update())
            self._run(run,principal)
            if self.boundary: self.boundary(s,run)
            deadline=(run.started_at or run.created_at)+timedelta(seconds=self.policy.deadline_seconds)
            if deadline<=self.clock(): raise ExecutionRejected('DEADLINE_EXCEEDED')
            return ExecutionContext(principal,run_id,deadline,self.allowed,self._stamp(principal,run_id,deadline,self.allowed))

    def _run(self,run,principal):
        if run is None or run.auth_version!=principal.auth_version or run.session_digest!=principal.session_digest:
            raise ExecutionRejected('NOT_FOUND')
        if run.status not in ('QUEUED','RUNNING') or run.cancel_requested_at is not None:
            raise ExecutionRejected('CANCELLED')

    def verify_context(self,ctx):
        if not isinstance(ctx,ExecutionContext) or not hmac.compare_digest(ctx.signature,self._stamp(ctx.principal,ctx.run_id,ctx.deadline,ctx.allowed)):
            raise ExecutionRejected('FORBIDDEN')

    def _boundary(self,session,ctx):
        self.verify_context(ctx)
        run=session.scalar(select(Run).where(Run.run_id==ctx.run_id,Run.user_id==ctx.principal.user_id).with_for_update())
        self._run(run,ctx.principal)
        if self.boundary: self.boundary(session,run)
        if min(ctx.deadline,(run.started_at or run.created_at)+timedelta(seconds=self.policy.deadline_seconds))<=self.clock():
            raise ExecutionRejected('DEADLINE_EXCEEDED')
        return run

    def check(self,ctx,operation,*,rate=False):
        self.verify_context(ctx)
        if operation not in ctx.allowed: raise ExecutionRejected('FORBIDDEN')
        with self.authorized(ctx.principal) as (s,*_): self._boundary(s,ctx)
        if rate:
            try:self.auth.limits.count('execution-user',ctx.principal.user_id,60,60)
            except RedisError:raise ExecutionRejected('DEPENDENCY_UNAVAILABLE') from None

    def reserve(self,ctx,operation,provider,request_hash,invocation,attempt,*,input_reserved=0,output_reserved=0):
        self.verify_context(ctx)
        with self.authorized(ctx.principal) as (s,*_):
            self._boundary(s,ctx)
            rows=list(s.scalars(select(Usage).where(Usage.run_id==ctx.run_id,Usage.user_id==ctx.principal.user_id,Usage.dispatch_kind=='OUTBOUND')))
            group=GROUP[operation]
            if sum(GROUP.get(r.kind)==group for r in rows)>=getattr(self.policy,group): raise ExecutionRejected('BUDGET_EXHAUSTED')
            if (sum(r.input_tokens if r.input_tokens is not None else r.reserved_input_tokens for r in rows)+input_reserved>self.policy.input_tokens or
                sum(r.output_tokens if r.output_tokens is not None else r.reserved_output_tokens for r in rows)+output_reserved>self.policy.output_tokens):
                raise ExecutionRejected('BUDGET_EXHAUSTED')
            row=Usage(usage_id=uuid4(),user_id=ctx.principal.user_id,run_id=ctx.run_id,invocation_id=invocation,attempt=attempt,
                kind=operation,provider=provider,status='PENDING',dispatch_kind='OUTBOUND',request_hash=request_hash,
                reserved_input_tokens=input_reserved,reserved_output_tokens=output_reserved,started_at=self.clock(),
                audit_json=snapshot({'accepted':False,'sent':None,'billing':{'cost':None,'currency':None}}))
            s.add(row);s.flush()
            return row.usage_id

    def settle(self,ctx,usage_id,observation,accepted,code,*,sent=True,cache_failure=False,evidence_id=None):
        # Revoked users cannot accept business data, but already emitted usage
        # must remain auditable. Only a signed context and its own reserved row.
        self.verify_context(ctx)
        with transaction(self.auth.engine) as s:
            s.scalar(select(Run).where(Run.run_id==ctx.run_id,Run.user_id==ctx.principal.user_id).with_for_update())
            row=s.scalar(select(Usage).where(Usage.usage_id==usage_id,Usage.run_id==ctx.run_id,Usage.user_id==ctx.principal.user_id).with_for_update())
            if row is None or row.status!='PENDING': raise ExecutionRejected('AUDIT_CONFLICT')
            row.finished_at=self.clock()
            row.input_tokens=observation.input_tokens if observation else None
            row.output_tokens=observation.output_tokens if observation else None
            row.model=observation.model if observation else None
            unknown=observation is None or (observation.error and observation.error.code in ('TIMEOUT','UNAVAILABLE'))
            row.status='UNKNOWN' if unknown else 'FAILED' if observation.status=='error' else 'PARTIAL' if (observation.billing.get('partial') or (row.kind=='model' and (row.input_tokens is None or row.output_tokens is None))) else 'SUCCEEDED'
            row.audit_json=snapshot({'accepted':accepted,'sent':sent,'outcome_code':code,'cache_failure':cache_failure,
                'evidence_id':str(evidence_id) if evidence_id else None,
                'billing':observation.billing if observation else {'cost':None,'currency':None},
                'reservation_to_settlement_ms':max(0,int((row.finished_at-row.started_at).total_seconds()*1000)),
                'over_estimate':bool((row.input_tokens or 0)>row.reserved_input_tokens and row.kind=='model')})

    def audit_reuse(self,ctx,operation,provider,request_hash,mode,observation,invocation,evidence_id=None):
        with self.authorized(ctx.principal) as (s,*_):
            self._boundary(s,ctx)
            s.add(Usage(user_id=ctx.principal.user_id,run_id=ctx.run_id,invocation_id=invocation,attempt=1,kind=operation,
                provider=provider,status='FAILED' if observation.status=='error' else 'SUCCEEDED',dispatch_kind=mode,request_hash=request_hash,started_at=self.clock(),finished_at=self.clock(),
                audit_json=snapshot({'accepted':observation.status!='error','sent':False,'provider_usage':None,'evidence_id':str(evidence_id) if evidence_id else None})))

    def rejected_wait(self,ctx,operation,provider,request_hash,invocation):
        self.verify_context(ctx)
        with transaction(self.auth.engine) as s:
            # Match authorized_transaction's user -> run order. Inserting Usage
            # also takes a user FK lock, so locking run first can deadlock with
            # an outbound reservation holding the user's authorization lock.
            s.scalar(select(User).where(User.user_id==ctx.principal.user_id).with_for_update())
            run=s.scalar(select(Run).where(Run.run_id==ctx.run_id,Run.user_id==ctx.principal.user_id).with_for_update())
            if run is None:raise ExecutionRejected('NOT_FOUND')
            s.add(Usage(user_id=ctx.principal.user_id,run_id=ctx.run_id,invocation_id=invocation,attempt=1,kind=operation,provider=provider,
                status='FAILED',dispatch_kind='REJECTED',request_hash=request_hash,started_at=self.clock(),finished_at=self.clock(),
                audit_json=snapshot({'accepted':False,'sent':False,'provider_usage':None,'outcome_code':'INFLIGHT_TIMEOUT'})))

    def accept(self,ctx,operation,observation):
        with self.authorized(ctx.principal) as (s,*_):
            self._boundary(s,ctx)
            if observation.status!='hit' or operation=='model': return None
            if observation.expires_at is not None and observation.expires_at<=self.clock(): raise ExecutionRejected('EVIDENCE_EXPIRED')
            evidence_id=uuid4()
            kind='WEB' if operation in ('search_web_guides','extract_web_content') else 'ROUTE' if operation=='get_route' else 'PLACE'
            s.add(Evidence(evidence_id=evidence_id,user_id=ctx.principal.user_id,run_id=ctx.run_id,kind=kind,
                provider=observation.source,source_url=None,observed_at=observation.observed_at,expires_at=observation.expires_at,
                data_origin=observation.data_origin,normalized_json=snapshot({'operation':operation,'data':observation.data}),raw_excerpt=None))
            return evidence_id

    def places(self,ctx,ids):
        found={}
        with self.authorized(ctx.principal) as (s,*_):
            self._boundary(s,ctx)
            rows=s.scalars(select(Evidence).where(Evidence.user_id==ctx.principal.user_id,Evidence.run_id==ctx.run_id,Evidence.kind=='PLACE',Evidence.provider=='amap'))
            for row in rows:
                if row.expires_at is None or row.expires_at<=self.clock(): continue
                for item in row.normalized_json.get('data',{}).get('items',[]):
                    if item.get('place_id') in ids and scoped_place(item): found[item['place_id']]=item
        if set(found)!=set(ids): raise ExecutionRejected('NOT_FOUND')
        return found

    def domain_facts(self,ctx,evidence_id,day):
        from app.domain.facts import Facts
        from app.execution.contracts import ToolResult
        from app.providers.domain_facts import route_facts,opening_unknown
        with self.authorized(ctx.principal) as (s,*_):
            self._boundary(s,ctx)
            row=s.scalar(select(Evidence).where(Evidence.evidence_id==evidence_id,Evidence.user_id==ctx.principal.user_id,Evidence.run_id==ctx.run_id,Evidence.provider=='amap'))
            if row is None or row.expires_at is None or row.expires_at<=self.clock(): raise ExecutionRejected('NOT_FOUND')
            payload=row.normalized_json;origin=row.data_origin
            result=ToolResult(status='hit',data=payload['data'],source='amap',observed_at=row.observed_at,expires_at=row.expires_at,evidence_id=row.evidence_id,error=None)
        if payload['operation']=='get_route':
            ids=[payload['data']['from_place_id'],payload['data']['to_place_id']]
            owned=self.places(ctx,ids)
            return route_facts(result,*[{'provider':'amap','place_id':key} for key in ids],day,data_origin=origin)
        if payload['operation']=='get_place_details' and payload['data'].get('items'):
            return opening_unknown(result,{'provider':'amap','place_id':payload['data']['items'][0]['place_id']},day,data_origin=origin)
        return Facts()

    def evidence(self,ctx,evidence_id):
        from app.execution.contracts import EvidenceView
        from app.providers.security import display_url
        with self.authorized(ctx.principal) as (s,*_):
            self._boundary(s,ctx)
            row=s.scalar(select(Evidence).where(Evidence.evidence_id==evidence_id,Evidence.user_id==ctx.principal.user_id,Evidence.run_id==ctx.run_id))
            if row is None:raise ExecutionRejected('NOT_FOUND')
            data=row.normalized_json['data'];items=data.get('items',[])
            refs=sorted(set(['amap:'+x['place_id'] for x in items if x.get('provider')=='amap']+
                ['amap:'+data[k] for k in ('from_place_id','to_place_id') if isinstance(data.get(k),str)]))
            missing=sorted(set(data.get('missing_fields',[])+[k for x in items for k in x.get('missing_fields',[])]))[:30]
            urls=[display_url(x.get('url')) for x in items if x.get('url')]
            return EvidenceView(evidence_id=row.evidence_id,kind=row.kind,source=row.provider,source_url=next((u for u in urls if u),None),
                observed_at=row.observed_at,expires_at=row.expires_at,data_origin=row.data_origin,content_excerpt='',subject_refs=refs,missing_fields=missing)
