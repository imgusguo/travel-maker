"""REST normalization: data only, never raw HTTP/SDK objects or raw errors."""
import asyncio
import hashlib
import json
import math
import re
from datetime import datetime,timedelta,timezone
from decimal import Decimal,InvalidOperation

from pydantic import ValidationError
from jsonschema import Draft202012Validator,FormatChecker,validators
from jsonschema.exceptions import ValidationError as SchemaValidationError
from app.domain.contracts import parse_rfc3339
from app.execution.contracts import Observation
from app.providers.http import JsonHttp,ProviderFailure
from app.providers.security import display_url,scoped_place


# JSON Schema treats 7.0 as an integer; model candidates require a JSON integer token.
ModelOutputValidator = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine('integer', lambda _, value: type(value) is int),
)
MODEL_OUTPUT_FORMATS = FormatChecker()


# The locked jsonschema dependencies do not register the optional date-time checker.
@MODEL_OUTPUT_FORMATS.checks('date-time', raises=ValueError)
def rfc3339_datetime(value):
    if not isinstance(value, str):
        return True
    parse_rfc3339(value)
    return True


def number(value):
    try:
        if isinstance(value,bool) or value is None or value==[]: return None
        n=Decimal(str(value))
        return n if n.is_finite() and n>=0 else None
    except (ValueError,InvalidOperation): return None


def integer(value):
    n=number(value)
    return int(n) if n is not None and n==int(n) else None


def minor(value):
    amount=number(value)
    return integer(amount*100) if amount is not None else None


def cleaned(value,secret):
    if isinstance(value,str): return value.replace(secret,'[REDACTED]')[:20000] if secret else value[:20000]
    if isinstance(value,list): return [cleaned(x,secret) for x in value]
    if isinstance(value,dict): return {k:cleaned(v,secret) for k,v in value.items()}
    return value


class Adapter:
    def __init__(self,name,base_url,key,*,fixture=False):
        self.name,self.key,self.origin=name,key,'FIXTURE' if fixture else 'REAL'
        self.http=JsonHttp(base_url,fixture=fixture)
        self.identity=name+'/'+hashlib.sha256(base_url.encode()).hexdigest()[:12]+'/'+self.origin

    def observation(self,operation,data,*,status='hit',billing=None,model=None,input_tokens=None,output_tokens=None):
        now=datetime.now(timezone.utc)
        ttl=21600 if operation in ('search_web_guides','extract_web_content') else 900 if operation=='get_route' else 86400
        return Observation(status=status,data=cleaned(data,self.key),source=self.name,observed_at=now,
            expires_at=now+timedelta(seconds=ttl) if operation!='model' else None,data_origin=self.origin,
            billing=billing or {'cost':None,'currency':None},model=model,input_tokens=input_tokens,output_tokens=output_tokens)

    async def close(self): await self.http.close()


class Tavily(Adapter):
    def __init__(self,key,*,base_url='https://api.tavily.com',fixture=False): super().__init__('tavily',base_url,key,fixture=fixture)

    async def call(self,operation,p,timeout):
        headers={'Authorization':'Bearer '+self.key}
        if operation=='search_web_guides':
            raw=await self.http.request('POST','/search',timeout=timeout,headers=headers,body={**p,'search_depth':'basic','topic':'general','include_answer':False,'include_raw_content':False,'include_usage':True})
            if not isinstance(raw.get('results'),list): raise ProviderFailure('INVALID_RESPONSE')
            items=[]
            for item in raw['results']:
                if not isinstance(item,dict): raise ProviderFailure('INVALID_RESPONSE')
                url=display_url(item.get('url'))
                if not url: continue
                items.append({'title':item.get('title') if isinstance(item.get('title'),str) else None,'url':url,
                    'snippet':item.get('content') if isinstance(item.get('content'),str) else None,'source':'tavily',
                    'missing_fields':[k for k in ('title','content') if not isinstance(item.get(k),str)],'verified_fact':False})
            usage=raw.get('usage') if isinstance(raw.get('usage'),dict) else {}
            return self.observation(operation,{'items':items,'coverage':'public_search_only'},status='hit' if items else 'miss',
                billing={'credits':integer(usage.get('credits')),'unit':'credit','cost':None,'currency':None})
        raw=await self.http.request('POST','/extract',timeout=timeout,headers=headers,body={'urls':p['urls'],'extract_depth':'basic','format':'markdown','timeout':min(10,max(1,timeout-2)),'include_usage':True})
        if not isinstance(raw.get('results'),list) or not isinstance(raw.get('failed_results',[]),list): raise ProviderFailure('INVALID_RESPONSE')
        requested=set(p['urls']);items={}
        for item in raw['results']:
            if not isinstance(item,dict) or item.get('url') not in requested: raise ProviderFailure('INVALID_RESPONSE')
            content=item.get('raw_content')
            truncated=isinstance(content,str) and len(content)>20000
            items[item['url']]={'url':item['url'],'status':'hit' if isinstance(content,str) and content else 'error',
                'content':content if isinstance(content,str) else None,'content_truncated':truncated,
                'missing_fields':(['content_tail'] if truncated else []) if isinstance(content,str) and content else ['raw_content'],
                'error':None if isinstance(content,str) and content else 'CONTENT_UNAVAILABLE','untrusted_instructions':True}
        for item in raw.get('failed_results',[]):
            if not isinstance(item,dict) or item.get('url') not in requested: raise ProviderFailure('INVALID_RESPONSE')
            items.setdefault(item['url'],{'url':item['url'],'status':'error','content':None,'missing_fields':['raw_content'],'error':'COVERAGE_OR_ACCESS_LIMIT'})
        for url in p['urls']: items.setdefault(url,{'url':url,'status':'error','content':None,'missing_fields':['provider_result'],'error':'MISSING_RESULT'})
        partial=any(x['status']=='error' or x.get('content_truncated') for x in items.values())
        usage=raw.get('usage') if isinstance(raw.get('usage'),dict) else {}
        billing={'credits':integer(usage.get('credits')),'unit':'credit','partial':partial,'cost':None,'currency':None}
        if not any(x['status']=='hit' for x in items.values()):
            billing['failed_items']=[{'url_sha256':hashlib.sha256(u.encode()).hexdigest(),'code':item['error']} for u,item in items.items()]
            raise ProviderFailure('UNAVAILABLE',category='EXTRACTION_UNAVAILABLE',billing=billing)
        return self.observation(operation,{'items':[items[u] for u in p['urls']],'coverage':'No login/access bypass; per URL results'},
            billing=billing)


class Amap(Adapter):
    def __init__(self,key,*,base_url='https://restapi.amap.com',fixture=False): super().__init__('amap',base_url,key,fixture=fixture)

    def business(self,raw):
        if raw.get('status')=='1': return
        code=raw.get('infocode')
        if code in ('10001','10005','10006','10007','10008','10009','10012','10013'): raise ProviderFailure('UNAUTHORIZED',category='AMAP_AUTH_OR_PERMISSION')
        if code in ('10003','10044'): raise ProviderFailure('RATE_LIMITED',False,category='AMAP_DAILY_QUOTA')
        if code in ('10004','10014','10019','10020','10021'): raise ProviderFailure('RATE_LIMITED',True,category='AMAP_QPS')
        if not isinstance(code,str): raise ProviderFailure('INVALID_RESPONSE')
        raise ProviderFailure('UNAVAILABLE',code in ('10002','10015','10016'),category='AMAP_BUSINESS_ERROR')

    def place(self,item):
        if not isinstance(item,dict) or not isinstance(item.get('id'),str) or not re.fullmatch(r'[A-Za-z0-9]{1,64}',item['id']): raise ProviderFailure('INVALID_RESPONSE')
        location=None
        try:
            parts=item['location'].split(',')
            if len(parts)==2 and all(math.isfinite(float(x)) for x in parts): location=[float(x) for x in parts]
        except (KeyError,TypeError,ValueError,AttributeError): pass
        name=item.get('name') if isinstance(item.get('name'),str) else None
        adcode=item.get('adcode') if isinstance(item.get('adcode'),str) else None
        return {'provider':'amap','place_id':item['id'],'name':name,'location':location,'coordinate_system':'GCJ-02','adcode':adcode,
            'opening':None,'price_minor':None,'missing_fields':['opening','price']+([] if location else ['location'])+([] if adcode else ['adcode'])+([] if name else ['name'])}

    async def call(self,operation,p,timeout):
        if operation in ('search_places','get_place_details'):
            params={'key':self.key,'output':'JSON','extensions':'all'}
            if operation=='search_places': params.update(keywords=p['query'],city='330100',citylimit='true',offset=5,page=1);path='/v3/place/text'
            else: params['id']=p['place_id'];path='/v3/place/detail'
            raw=await self.http.request('GET',path,timeout=timeout,params=params);self.business(raw)
            if not isinstance(raw.get('pois'),list): raise ProviderFailure('INVALID_RESPONSE')
            items=[self.place(x) for x in raw['pois']]
            # Keep only known in-scope results; missing geo identity remains a
            # visible candidate gap, never usable as route authorization.
            items=[x for x in items if (x['adcode'] is None or x['adcode'].startswith('3301'))
                and (x['location'] is None or (119.8<=x['location'][0]<=120.5 and 30.0<=x['location'][1]<=30.5))]
            if operation=='get_place_details' and any(x['place_id']!=p['place_id'] for x in items): raise ProviderFailure('INVALID_RESPONSE')
            if operation == 'get_place_details' and self.origin == 'FIXTURE':
                # The isolated detail simulator can provide explicit environment facts.
                environments = {x['id']: x.get('environment') for x in raw['pois']}
                for item in items:
                    environment = environments[item['place_id']]
                    if environment in ('INDOOR', 'OUTDOOR', 'MIXED'):
                        item['environment'] = environment
            return self.observation(operation,{'items':items,'scope':'Hangzhou urban bounding box; incomplete candidates cannot route'},status='hit' if items else 'miss')
        mode=p['mode']
        path={'walk':'walking','public_transit':'transit/integrated','taxi':'driving'}[mode]
        params={'key':self.key,'origin':p['origin'],'destination':p['destination'],'output':'JSON'}
        if mode=='public_transit': params.update(city='杭州',date=p['date'],time=p['time'],extensions='all')
        raw=await self.http.request('GET','/v3/direction/'+path,timeout=timeout,params=params);self.business(raw)
        route=raw.get('route')
        if not isinstance(route,dict): raise ProviderFailure('INVALID_RESPONSE')
        paths=route.get('transits' if mode=='public_transit' else 'paths')
        if not isinstance(paths,list): raise ProviderFailure('INVALID_RESPONSE')
        if not paths: return self.observation(operation,{'route':None,'reason':'NO_MATCHING_ROUTE'},status='miss')
        first=paths[0]
        if not isinstance(first,dict): raise ProviderFailure('INVALID_RESPONSE')
        seconds=number(first.get('duration')); distance=integer(first.get('distance'))
        quote=number(route.get('taxi_cost')) if mode=='taxi' else number(first.get('cost')) if mode=='public_transit' else None
        return self.observation(operation,{'from_place_id':p['from_place_id'],'to_place_id':p['to_place_id'],'date':p['date'],
            'mode':mode,'duration_minutes':int(math.ceil(seconds/60)) if seconds is not None else None,'distance_meters':distance,
            'status':'KNOWN' if seconds is not None else 'UNKNOWN','evidence_precision':'provider_estimate',
            'profile':'driving_estimate_not_taxi_dispatch' if mode=='taxi' else mode,
            'quote_total_minor':minor(quote),'quote_currency':'CNY','quote_basis':'VEHICLE' if mode=='taxi' else 'PERSON',
            'per_person_cost_minor':None,'missing_fields':(['duration'] if seconds is None else [])+(['price'] if quote is None else []),
            'limitations':['No verified per-person taxi fare or live taxi dispatch'] if mode=='taxi' else []})


class StructuredChat(Adapter):
    def __init__(self,key,base_url,model,*,fixture=False):
        base_url=base_url.rstrip('/')
        if base_url.endswith('/chat/completions'): base_url=base_url[:-len('/chat/completions')]
        super().__init__('configured-chat',base_url,key,fixture=fixture)
        self.model=model
        self.identity+='/'+model+'/strict-json-schema-v1'

    async def call(self,operation,p,timeout):
        raw=await self.http.request('POST','/chat/completions',timeout=timeout,headers={'Authorization':'Bearer '+self.key},
            body={'model':self.model,'messages':[{'role':'user','content':p['prompt']}],
                'max_completion_tokens':p['max_output_tokens'],'response_format':{'type':'json_schema','json_schema':{'name':'travel_result','strict':True,'schema':p['schema']}}})
        usage=raw.get('usage') if isinstance(raw.get('usage'),dict) else {}
        input_tokens=integer(usage.get('prompt_tokens'));output_tokens=integer(usage.get('completion_tokens'))
        actual_model=cleaned(raw['model'],self.key)[:200] if isinstance(raw.get('model'),str) else None
        try:
            choices=raw.get('choices')
            if not isinstance(choices,list) or not choices or not isinstance(choices[0],dict):
                raise ProviderFailure('INVALID_RESPONSE',category='MODEL_INVALID_ENVELOPE')
            choice=choices[0];message=choice.get('message')
            if not isinstance(message,dict):
                raise ProviderFailure('INVALID_RESPONSE',category='MODEL_INVALID_ENVELOPE')
            if message.get('refusal'): raise ProviderFailure('INVALID_RESPONSE',category='MODEL_REFUSAL')
            if choice.get('finish_reason')!='stop': raise ProviderFailure('INVALID_RESPONSE',category='MODEL_TRUNCATED_OR_INCOMPLETE')
            content=message.get('content')
            if not isinstance(content,str):
                raise ProviderFailure('INVALID_RESPONSE',category='MODEL_INVALID_ENVELOPE')
            try: candidate=json.loads(content,parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
            except (TypeError,ValueError): raise ProviderFailure('INVALID_RESPONSE',category='MODEL_INVALID_JSON') from None
            observation=self.observation(operation,candidate,model=actual_model,input_tokens=input_tokens,output_tokens=output_tokens,
                billing={'cost':None,'currency':None,'requested_model':self.model,'pricing_version':None})
            # Check the exact redacted JSON first, then let the domain model parse
            # JSON date, timestamp and UUID strings and run its custom validators.
            ModelOutputValidator(p['schema'],format_checker=MODEL_OUTPUT_FORMATS).validate(observation.data)
            p['output_model'].model_validate_json(json.dumps(observation.data))
        except (ValidationError,SchemaValidationError): failure=ProviderFailure('INVALID_RESPONSE',category='MODEL_INVALID_SCHEMA')
        except ProviderFailure as error: failure=error
        except (KeyError,IndexError,TypeError): failure=ProviderFailure('INVALID_RESPONSE',category='MODEL_INVALID_ENVELOPE')
        else:
            return observation
        # Even invalid/refused/truncated output may have billable actual usage.
        failure.input_tokens,failure.output_tokens,failure.model=input_tokens,output_tokens,actual_model
        raise failure from None
