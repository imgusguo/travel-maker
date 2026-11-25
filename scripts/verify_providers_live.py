"""Explicit live-only, small capped calls; temporary PG/auth context, no planner.

No credential/endpoint/prompt/remote exception output. The durable .local cap
file prevents a rerun from silently repeating the authorized paid requests.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import time
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from pydantic import StrictInt,StrictStr
from app.auth.service import AuthService
from app.config import load_settings
from app.domain.contracts import StrictModel
from app.execution.contracts import Policy
from app.execution.executor import ToolExecutor
from app.persistence.database import transaction
from app.persistence.models import Usage
from app.providers.config import ProviderSettings
from app.providers.security import scoped_place
from tests.persistence_support import Actor,submission,isolated_database,CREATED,CLEANED
from sqlalchemy import select


class SmokeOutput(StrictModel):
    city: StrictStr
    days: StrictInt
    summary: StrictStr


CAPS={'model':1,'search_web_guides':1,'extract_web_content':1,'search_places':1,'get_place_details':1,
      'get_route:walk':1,'get_route:public_transit':1,'get_route:taxi':1}


class Capped:
    def __init__(self,adapter,path,counts):
        self.adapter,self.path,self.counts=adapter,path,counts
        self.name,self.identity,self.origin=adapter.name,adapter.identity,adapter.origin
    async def call(self,operation,p,timeout):
        key=operation+':'+p['mode'] if operation=='get_route' else operation
        if self.counts.get(key,0)>=CAPS[key]: raise RuntimeError('LIVE_CALL_LIMIT')
        self.counts[key]=self.counts.get(key,0)+1
        temporary=self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.counts,indent=2)+'\n',encoding='utf-8');os.replace(temporary,self.path)
        return await self.adapter.call(operation,p,timeout)
    async def close(self): await self.adapter.close()


def summarize(value):
    if hasattr(value,'candidate'):
        return {'status':'PASS' if value.status=='hit' else 'FAIL','structured_valid':value.status=='hit',
            'actual_model':value.model,'input_tokens':value.input_tokens,'output_tokens':value.output_tokens,
            'cost':None,'currency':None,'error':value.error.model_dump() if value.error else None}
    data=value.data or {};items=data.get('items',[])
    summary={'status':'PASS' if value.status=='hit' else 'PARTIAL' if value.status=='miss' else 'FAIL',
        'observation':value.status,'source':value.source,'observed_at':value.observed_at.isoformat(),
        'expires_at':value.expires_at.isoformat() if value.expires_at else None,'error':value.error.model_dump() if value.error else None}
    if 'duration_minutes' in data:
        summary.update({k:data.get(k) for k in ('mode','duration_minutes','distance_meters','profile','quote_total_minor','quote_currency','quote_basis','per_person_cost_minor','missing_fields','limitations')})
        if data.get('duration_minutes') is None or data.get('limitations'):summary['status']='PARTIAL'
    elif items:
        summary['items']=[]
        for item in items:
            entry={k:item.get(k) for k in ('place_id','coordinate_system','adcode','missing_fields','status','error') if k in item}
            if item.get('url'):
                from urllib.parse import urlsplit
                entry['domain']=urlsplit(item['url']).hostname
            if isinstance(item.get('content'),str):
                entry['content_characters']=len(item['content']);entry['content_sha256']=hashlib.sha256(item['content'].encode()).hexdigest()
            if item.get('status')=='error':summary['status']='PARTIAL'
            summary['items'].append(entry)
    return summary


def capture_usage(auth,run_id,evidence):
    with transaction(auth.engine) as s:
        usage=list(s.scalars(select(Usage).where(Usage.run_id==run_id)))
        evidence['usage']=[{'operation':r.kind,'dispatch':r.dispatch_kind,'attempt':r.attempt,'status':r.status,
            'model':r.model,'input_tokens':r.input_tokens,'output_tokens':r.output_tokens,'estimated_cost_minor':r.estimated_cost_minor,'pricing_version':r.pricing_version,'audit':r.audit_json} for r in usage]


async def exercise(auth,principal,run_id,settings,evidence,capfile,counts,supplement=False):
    raw=settings.adapters()
    wrappers={id(a):Capped(a,capfile,counts) for a in raw.values()}
    adapters={op:wrappers[id(a)] for op,a in raw.items()}
    async with ToolExecutor(auth,adapters,policy=Policy(model=1,search=1,extract=1,place=2,route=3,attempts=1,max_output_tokens=1024 if supplement else 256)) as ex:
        ctx=ex.bind(principal,run_id)
        async def call(operation,p=None):
            started=time.monotonic()
            if operation not in adapters:
                evidence['operations'][operation]={'status':'NOT_RUN','reason':'Missing project configuration'};return None
            try:
                value=await ex.model(ctx,'Return exactly city 杭州, days 1 and a short public summary in the required schema.',SmokeOutput) if operation=='model' else await ex.execute(ctx,operation,p)
                label=operation+':'+p['mode'] if operation=='get_route' else operation
                evidence['operations'][label]=summarize(value)
                evidence['operations'][label]['elapsed_ms']=int((time.monotonic()-started)*1000)
                return value
            except Exception as error:
                code=getattr(error,'code',None)
                label=operation+':'+p['mode'] if operation=='get_route' else operation
                evidence['operations'][label]={'status':'FAIL','error_code':code if code in ('BUDGET_EXHAUSTED','AUTH_REQUIRED','CANCELLED','DEPENDENCY_UNAVAILABLE','NOT_FOUND','INVALID_REQUEST','DEADLINE_EXCEEDED') else type(error).__name__}
                evidence['operations'][label]['elapsed_ms']=int((time.monotonic()-started)*1000)
                return None
        await call('model')
        if supplement:
            await call('extract_web_content',{'urls':['https://zh.wikipedia.org/wiki/西湖']})
            capture_usage(auth,run_id,evidence)
            return
        search=await call('search_web_guides',{'query':'杭州 西湖 官方 游览 指南','max_results':3})
        if search and search.status=='hit':
            urls=[x['url'] for x in search.data.get('items',[])][:2]
            if urls: await call('extract_web_content',{'urls':urls})
        evidence['operations'].setdefault('extract_web_content',{'status':'NOT_RUN','reason':'No approved search target'})
        places=await call('search_places',{'query':'西湖'})
        items=[x for x in places.data.get('items',[]) if scoped_place(x)] if places and places.status=='hit' else []
        if items: await call('get_place_details',{'place_id':items[0]['place_id']})
        else:evidence['operations']['get_place_details']={'status':'NOT_RUN','reason':'No in-scope owned POI'}
        if len(items)>=2:
            for mode in ('walk','public_transit','taxi'):
                await call('get_route',{'from_place_id':items[0]['place_id'],'to_place_id':items[1]['place_id'],'mode':mode,'date':'2026-11-02','time':'10:00'})
        for mode in ('walk','public_transit','taxi'):
            evidence['operations'].setdefault('get_route:'+mode,{'status':'NOT_RUN','reason':'Fewer than two in-scope POIs'})
    capture_usage(auth,run_id,evidence)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--enable-live',action='store_true')
    parser.add_argument('--supplement',action='store_true',help='Separate explicit authorization required: only 1 model (1024 max output) and 1 public West Lake extract')
    parser.add_argument('--evidence',required=True,type=Path)
    args=parser.parse_args()
    config=ProviderSettings.local()
    evidence={'scope':'P0-06 live adapters with temporary authorized internal context; not planning acceptance',
        'configuration_presence':config.presence(),'authorized_caps':CAPS,'operations':{},'cost_currency':None,'fixture_fallback':False}
    capfile=ROOT/('.local/p006-live-supplement-counts.json' if args.supplement else '.local/p006-live-call-counts.json');lock=ROOT/'.local/p006-live.lock'
    if args.supplement:
        evidence['authorized_caps']={'model':1,'extract_web_content':1};evidence['supplement_only']=True
    if not args.enable_live:
        evidence['result']='NOT_RUN';evidence['reason']='Explicit --enable-live required'
        args.evidence.parent.mkdir(parents=True,exist_ok=True);args.evidence.write_text(json.dumps(evidence,indent=2)+'\n',encoding='utf-8');return 2
    descriptor=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY);os.close(descriptor)
    counts=json.loads(capfile.read_text(encoding='utf-8')) if capfile.exists() else {}
    auth=None;prefix=None;exit_code=1
    try:
        with isolated_database() as engine:
            settings=load_settings().model_copy(update={'app_env':'test','database_url':load_settings().database_url.__class__(engine.url.render_as_string(hide_password=False))})
            auth=AuthService(settings);prefix='tm:test:p006_live_'+uuid4().hex+':'
            auth.prefix=auth.limits.prefix=prefix
            try:
                username='live_'+uuid4().hex[:12];password=secrets.token_urlsafe(32)
                auth.register(username,password);principal,_=auth.login(username,password,'198.51.100.82')
                with transaction(auth.engine) as s:run_id=submission(s,Actor(principal.user_id,principal.session_digest),content='Controlled P0-06 live adapter acceptance').run_id
                asyncio.run(exercise(auth,principal,run_id,config,evidence,capfile,counts,args.supplement))
            finally:
                keys=list(auth.redis.scan_iter(match=prefix+'*'))
                if keys:auth.redis.delete(*keys)
                evidence['redis_owned_namespace_cleaned']=not list(auth.redis.scan_iter(match=prefix+'*'))
                evidence['owned_redis_namespace']=prefix
                auth.close();auth=None
        group={'EXT-LLM':['model'],'EXT-WEB':['search_web_guides','extract_web_content'],
               'EXT-AMAP':['search_places','get_place_details','get_route:walk','get_route:public_transit','get_route:taxi']}
        evidence['dependencies']={}
        for name,ops in group.items():
            states=[evidence['operations'].get(op,{'status':'NOT_RUN'})['status'] for op in ops]
            evidence['dependencies'][name]='NOT_RUN' if all(x=='NOT_RUN' for x in states) else 'FAIL' if all(x=='FAIL' for x in states) else 'PASS' if all(x=='PASS' for x in states) else 'PARTIAL'
        evidence['result']='PASS' if all(x=='PASS' for x in evidence['dependencies'].values()) else 'PARTIAL'
        exit_code=0 if not any(v['status']=='FAIL' for v in evidence['operations'].values()) else 1
    except Exception as error:
        evidence['result']='FAIL';evidence['error_type']=type(error).__name__
    finally:
        if auth:auth.close()
        lock.unlink(missing_ok=True)
        evidence['actual_call_counts']=counts;evidence['created_databases']=CREATED;evidence['cleaned_databases']=CLEANED
        evidence['database_cleanup_complete']=sorted(CREATED)==sorted(CLEANED)
        args.evidence.parent.mkdir(exist_ok=True,parents=True)
        args.evidence.write_text(json.dumps(evidence,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({'result':evidence['result'],'dependencies':evidence.get('dependencies',{}),'evidence':str(args.evidence),'exit_code':exit_code}))
    return exit_code


if __name__=='__main__': raise SystemExit(main())
