import asyncio
import json
from datetime import datetime,timezone
from uuid import uuid4

from pydantic import ValidationError
from redis.exceptions import RedisError
from app.execution.contracts import (
    Details,ExecutionRejected,ExtractWeb,ModelResult,Observation,Policy,RouteQuery,SearchPlaces,SearchWeb,ToolError,ToolResult,
)
from app.execution.ledger import Ledger,canonical,sha
from app.providers.http import ProviderFailure
from app.providers.security import addresses,public_url


class ToolExecutor:
    def __init__(self,auth,adapters,*,policy=None,resolver=addresses,boundary=None):
        self.auth,self.adapters=auth,dict(adapters)
        self.policy=policy or Policy()
        self.ledger=Ledger(auth,self.policy,self.adapters,boundary=boundary)
        self.resolver=resolver
        self.prefix=auth.prefix+'tool_cache:'
        self.inflight={}
        self.slots=asyncio.Semaphore(self.policy.concurrency)
        self.closed=False

    async def __aenter__(self): return self
    async def __aexit__(self,*args): await self.close()

    async def close(self):
        self.closed=True
        for adapter in set(self.adapters.values()): await adapter.close()

    def bind(self,principal,run_id): return self.ledger.bind(principal,run_id)

    async def _check(self,ctx,operation,rate=False):
        if self.closed: raise ExecutionRejected('EXECUTOR_CLOSED')
        await asyncio.to_thread(self.ledger.check,ctx,operation,rate=rate)

    def remaining(self,ctx):
        return max(0,(ctx.deadline-self.ledger.clock()).total_seconds())

    async def prepare(self,ctx,operation,parameters):
        models={'search_web_guides':SearchWeb,'extract_web_content':ExtractWeb,'search_places':SearchPlaces,'get_place_details':Details,'get_route':RouteQuery}
        try: p=models[operation].model_validate(parameters).model_dump(mode='json')
        except (KeyError,ValidationError): raise ExecutionRejected('INVALID_REQUEST') from None
        if operation=='extract_web_content':
            p['urls']=[await public_url(url,self.resolver) for url in p['urls']]
            if len(set(p['urls']))!=len(p['urls']): raise ExecutionRejected('INVALID_REQUEST')
        elif operation=='get_place_details': await asyncio.to_thread(self.ledger.places,ctx,[p['place_id']])
        elif operation=='get_route':
            places=await asyncio.to_thread(self.ledger.places,ctx,[p['from_place_id'],p['to_place_id']])
            p['origin']=','.join(f'{x:.6f}' for x in places[p['from_place_id']]['location'])
            p['destination']=','.join(f'{x:.6f}' for x in places[p['to_place_id']]['location'])
        return p

    async def model(self,ctx,prompt,output_model):
        if not isinstance(prompt,str) or not 1<=len(prompt)<=20000 or not hasattr(output_model,'model_json_schema'):
            raise ExecutionRejected('INVALID_REQUEST')
        return await self._execute(ctx,'model',{'prompt':prompt,'schema':output_model.model_json_schema(),
            'output_model':output_model,'max_output_tokens':self.policy.max_output_tokens})

    async def execute(self,ctx,operation,parameters):
        if operation=='model': raise ExecutionRejected('INVALID_REQUEST')
        await self._check(ctx,operation,rate=True)
        return await self._execute(ctx,operation,await self.prepare(ctx,operation,parameters),checked=True)

    async def _cache_read(self,key,source,origin):
        try:
            raw=await asyncio.to_thread(self.auth.redis.get,key)
            if raw is None: return None,False
            if len(raw)>2_000_000: return None,True
            item=Observation.model_validate_json(raw)
            if item.source!=source or item.data_origin!=origin or item.status!='hit' or not isinstance(item.data,dict) or item.error is not None:
                return None,True
            if item.expires_at is None or item.expires_at<=datetime.now(timezone.utc): return None,False
            if item.observed_at>datetime.now(timezone.utc): return None,True
            return item,False
        except (RedisError,ValidationError): return None,True

    async def _cache_write(self,key,observation):
        if observation.status!='hit' or observation.expires_at is None: return False
        ttl=int((observation.expires_at-datetime.now(timezone.utc)).total_seconds())
        if ttl<=0: return False
        try:
            return not bool(await asyncio.to_thread(self.auth.redis.set,key,observation.model_dump_json(),ex=ttl))
        except RedisError: return True

    async def _publish(self,ctx,op,adapter,params_hash,observation,invocation,mode=None):
        evidence=await asyncio.to_thread(self.ledger.accept,ctx,op,observation)
        if mode: await asyncio.to_thread(self.ledger.audit_reuse,ctx,op,adapter.name,params_hash,mode,observation,invocation,evidence)
        if op=='model':
            return ModelResult(status='error' if observation.status=='error' else 'hit',candidate=observation.data,
                model=observation.model,input_tokens=None if mode else observation.input_tokens,output_tokens=None if mode else observation.output_tokens,
                error=observation.error,invocation_id=invocation,dispatch_kind=mode or 'OUTBOUND')
        return ToolResult(status=observation.status,data=observation.data,source=observation.source,observed_at=observation.observed_at,
            expires_at=observation.expires_at,evidence_id=evidence,error=observation.error)

    async def _execute(self,ctx,op,p,checked=False):
        if not checked: await self._check(ctx,op,rate=True)
        adapter=self.adapters[op]
        safe_params={k:v for k,v in p.items() if k!='output_model'}
        params_hash=sha([adapter.identity,op,safe_params])
        key=self.prefix+sha([str(ctx.principal.user_id),adapter.identity,op,safe_params])
        invocation=uuid4()
        cache_failed=False
        if op!='model':
            cached,cache_failed=await self._cache_read(key,adapter.name,adapter.origin)
            if cached is not None: return await self._publish(ctx,op,adapter,params_hash,cached,invocation,'CACHE')
        flight=(str(ctx.principal.user_id),str(ctx.run_id),params_hash)
        waiting=self.inflight.get(flight)
        if waiting is not None:
            try:
                observation=await asyncio.wait_for(asyncio.shield(waiting),min(self.policy.wait_timeout,self.remaining(ctx)))
            except TimeoutError:
                await asyncio.to_thread(self.ledger.rejected_wait,ctx,op,adapter.name,params_hash,invocation)
                raise ExecutionRejected('INFLIGHT_TIMEOUT') from None
            await self._check(ctx,op)
            return await self._publish(ctx,op,adapter,params_hash,observation,invocation,'COALESCED')
        future=asyncio.get_running_loop().create_future()
        self.inflight[flight]=future
        try:
            observation=await self._outbound(ctx,op,p,adapter,params_hash,invocation,key,cache_failed)
            future.set_result(observation)
            # The outbound attempt already performed atomic authorization/data
            # acceptance. Return that evidence reference without duplicating it.
            return self._published.pop(invocation)
        except BaseException as error:
            if not future.done(): future.set_exception(error);future.exception()
            raise
        finally: self.inflight.pop(flight,None)

    async def _outbound(self,ctx,op,p,adapter,params_hash,invocation,key,cache_failed):
        if not hasattr(self,'_published'): self._published={}
        for attempt in range(1,self.policy.attempts+1):
            await self._check(ctx,op)
            timeout=min(self.remaining(ctx),self.policy.model_timeout if op=='model' else self.policy.tool_timeout)
            if timeout<=0: raise ExecutionRejected('DEADLINE_EXCEEDED')
            try: await asyncio.wait_for(self.slots.acquire(),min(timeout,self.policy.wait_timeout))
            except TimeoutError: raise ExecutionRejected('CONCURRENCY_TIMEOUT') from None
            usage_id=None;observation=None;sent=False;settled=False
            try:
                input_reserved=len(canonical({k:v for k,v in p.items() if k!='output_model'}).encode())+2048 if op=='model' else 0
                output_reserved=p['max_output_tokens'] if op=='model' else 0
                usage_id=await asyncio.to_thread(self.ledger.reserve,ctx,op,adapter.name,params_hash,invocation,attempt,
                    input_reserved=input_reserved,output_reserved=output_reserved)
                await self._check(ctx,op)
                timeout=min(self.remaining(ctx),timeout)
                if timeout<=0: raise ExecutionRejected('DEADLINE_EXCEEDED')
                sent=True
                try:
                    async with asyncio.timeout(timeout): observation=await adapter.call(op,p,timeout)
                except (ProviderFailure,TimeoutError) as error:
                    error=error if isinstance(error,ProviderFailure) else ProviderFailure('TIMEOUT',True)
                    observation=Observation(status='error',data=None,source=adapter.name,observed_at=datetime.now(timezone.utc),expires_at=None,
                        data_origin=adapter.origin,error=ToolError(code=error.code,message=error.category,retryable=error.retryable),retry_after=error.retry_after,
                        model=getattr(error,'model',None),input_tokens=getattr(error,'input_tokens',None),output_tokens=getattr(error,'output_tokens',None),
                        billing={**error.billing,'cost':None,'currency':None,'error_category':error.category})
                await self._check(ctx,op)
                should_retry=observation.error and observation.error.retryable and attempt<self.policy.attempts
                if not should_retry:
                    published=await self._publish(ctx,op,adapter,params_hash,observation,invocation)
                    if op!='model': cache_failed=await self._cache_write(key,observation) or cache_failed
                    self._published[invocation]=published
                await asyncio.to_thread(self.ledger.settle,ctx,usage_id,observation,not bool(should_retry) and observation.status!='error','RETRY' if should_retry else 'RETURNED',cache_failure=cache_failed,
                    evidence_id=getattr(self._published.get(invocation),'evidence_id',None))
                settled=True
            except BaseException as error:
                if usage_id is not None and not settled:
                    try: await asyncio.shield(asyncio.to_thread(self.ledger.settle,ctx,usage_id,observation,False,getattr(error,'code','CANCELLED_OR_FAILED'),sent=sent,cache_failure=cache_failed))
                    except Exception: pass  # PENDING reservation remains conservative if PG itself fails.
                self._published.pop(invocation,None)
                raise
            finally: self.slots.release()
            if not should_retry: return observation
            delay=observation.retry_after if observation.retry_after is not None else 0.05*attempt
            if delay>=self.remaining(ctx): raise ExecutionRejected('DEADLINE_EXCEEDED')
            await asyncio.sleep(delay)
