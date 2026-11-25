import asyncio
import copy
import logging
import time

import pytest
from pydantic import StrictStr
from app.domain.contracts import StrictModel
from app.execution.contracts import ExecutionRejected
from app.providers.adapters import Amap,StructuredChat,Tavily
from app.providers.http import ProviderFailure
from app.providers.security import public_url
from tests.provider_stub import server

KEY='FIXTURE-secret-not-real'


class Answer(StrictModel):
    answer: StrictStr


def run(coro): return asyncio.run(coro)


@pytest.mark.parametrize('status,code,retry',[(401,'UNAUTHORIZED',False),(403,'UNAUTHORIZED',False),(402,'UNAVAILABLE',False),(404,'UNAVAILABLE',False),(429,'RATE_LIMITED',True),(503,'UNAVAILABLE',True),(302,'UNAVAILABLE',False)])
def test_real_http_status_safe_classification(status,code,retry,caplog):
    with server() as stub:
        stub.handler=lambda *args:(status,{'error':KEY},{'Retry-After':'0.01'})
        async def scenario():
            adapter=Tavily(KEY,base_url=stub.url,fixture=True)
            try:
                with pytest.raises(ProviderFailure) as error: await adapter.call('search_web_guides',{'query':'private prompt','max_results':1},1)
                assert error.value.code==code and error.value.retryable==retry
                assert KEY not in str(error.value) and 'private prompt' not in str(error.value)
            finally: await adapter.close()
        caplog.set_level(logging.DEBUG);run(scenario())
        assert KEY not in caplog.text and 'private prompt' not in caplog.text


@pytest.mark.parametrize('body,expected',[(b'not json','INVALID_RESPONSE'),({'results':[]},'miss'),({'results':[{}]},'miss')])
def test_search_invalid_or_miss(body,expected):
    with server() as stub:
        stub.handler=lambda *args:(200,body,{})
        async def scenario():
            a=Tavily(KEY,base_url=stub.url,fixture=True)
            try:
                if expected=='INVALID_RESPONSE':
                    with pytest.raises(ProviderFailure): await a.call('search_web_guides',{'query':'杭州','max_results':1},1)
                else: assert (await a.call('search_web_guides',{'query':'杭州','max_results':1},1)).status==expected
            finally: await a.close()
        run(scenario())


def test_extract_partial_and_wire_fields():
    with server() as stub:
        async def scenario():
            a=Tavily(KEY,base_url=stub.url,fixture=True)
            try:
                result=await a.call('extract_web_content',{'urls':['https://example.org/a','https://example.org/b']},1)
                assert result.status=='hit' and result.billing['partial']
                assert [x['status'] for x in result.data['items']]==['hit','error']
                assert stub.requests[0]['authorization']=='Bearer '+KEY
                assert stub.requests[0]['body']['format']=='markdown' and stub.requests[0]['body']['timeout']==1
                assert result.data_origin=='FIXTURE'
            finally: await a.close()
        run(scenario())


@pytest.mark.parametrize('damage,category',[('invalid_json','MODEL_INVALID_JSON'),('schema','MODEL_INVALID_SCHEMA'),('refusal','MODEL_REFUSAL'),('truncated','MODEL_TRUNCATED_OR_INCOMPLETE'),('usage_missing',None),('valid',None)])
def test_model_real_http_structured_validation_and_usage(damage,category):
    with server() as stub:
        def handler(path,q,p):
            status,data,headers=stub.respond(path,q,p)
            if damage=='invalid_json': data['choices'][0]['message']['content']='bad JSON'
            if damage=='schema': data['choices'][0]['message']['content']='{"answer":1}'
            if damage=='refusal': data['choices'][0]['message']['refusal']='No'
            if damage=='truncated': data['choices'][0]['finish_reason']='length'
            if damage=='usage_missing': data.pop('usage')
            return status,data,headers
        stub.handler=handler
        async def scenario():
            a=StructuredChat(KEY,stub.url,'fixture-structured',fixture=True)
            try:
                args={'prompt':'Return FIXTURE','output_model':Answer,'schema':Answer.model_json_schema(),'max_output_tokens':64}
                if category:
                    with pytest.raises(ProviderFailure) as error: await a.call('model',args,1)
                    assert error.value.category==category
                    assert error.value.input_tokens==12 and error.value.output_tokens==8
                else:
                    result=await a.call('model',args,1)
                    assert result.data=={'answer':'FIXTURE'}
                    assert result.input_tokens==(None if damage=='usage_missing' else 12)
                body=stub.requests[0]['body']
                assert body['response_format']['json_schema']['strict'] is True and body['max_completion_tokens']==64
            finally: await a.close()
        run(scenario())


@pytest.mark.parametrize('code,expected',[('10001','UNAUTHORIZED'),('10012','UNAUTHORIZED'),('10003','RATE_LIMITED'),('10004','RATE_LIMITED'),('10016','UNAVAILABLE'),('20000','UNAVAILABLE')])
def test_amap_business_errors_are_not_misses(code,expected):
    with server() as stub:
        stub.handler=lambda *args:(200,{'status':'0','infocode':code,'info':KEY},{})
        async def scenario():
            a=Amap(KEY,base_url=stub.url,fixture=True)
            try:
                with pytest.raises(ProviderFailure) as error: await a.call('search_places',{'query':'杭州'},1)
                assert error.value.code==expected and KEY not in str(error.value)
            finally: await a.close()
        run(scenario())


@pytest.mark.parametrize('mode,minutes,quote',[('walk',20,None),('public_transit',30,350),('taxi',20,1850)])
def test_amap_routes_units_and_unknown_per_person(mode,minutes,quote):
    with server() as stub:
        async def scenario():
            a=Amap(KEY,base_url=stub.url,fixture=True)
            try:
                p={'mode':mode,'from_place_id':'BTESTA','to_place_id':'BTESTB','origin':'120.15,30.25','destination':'120.16,30.26','date':'2026-11-02','time':'10:00'}
                result=await a.call('get_route',p,1)
                assert result.data['duration_minutes']==minutes and result.data['quote_total_minor']==quote
                assert result.data['per_person_cost_minor'] is None
                if mode=='taxi': assert result.data['profile']=='driving_estimate_not_taxi_dispatch'
            finally: await a.close()
        run(scenario())


@pytest.mark.parametrize('value',['file:///tmp/a','http://example.org','https://localhost/a','https://127.0.0.1','https://[::1]','https://10.0.0.1','https://user:pass@example.org','https://example.org?key=secret','https://example.org:8443','https://example.org\\@127.0.0.1'])
def test_extract_target_rejection(value):
    async def resolver(host): return ['10.0.0.1']
    with pytest.raises(ExecutionRejected): run(public_url(value,resolver))


def test_dns_public_to_private_and_mixed_are_rejected():
    async def mixed(host): return ['93.184.216.34','127.0.0.1']
    with pytest.raises(ExecutionRejected): run(public_url('https://example.org/a',mixed))


def test_real_http_timeout_and_resource_close():
    with server() as stub:
        def delayed(*args): time.sleep(.2); return stub.respond(*args)
        stub.handler=delayed
        async def scenario():
            a=Tavily(KEY,base_url=stub.url,fixture=True)
            try:
                with pytest.raises(ProviderFailure) as error: await a.call('search_web_guides',{'query':'杭州','max_results':1},.03)
                assert error.value.code=='TIMEOUT'
            finally: await a.close()
            assert a.http.client.is_closed
        run(scenario())


def test_quota_429_is_not_retryable_rate_limit():
    with server() as stub:
        stub.handler=lambda *args:(429,{'error':{'code':'insufficient_quota','message':KEY}}, {})
        async def scenario():
            a=Tavily(KEY,base_url=stub.url,fixture=True)
            try:
                with pytest.raises(ProviderFailure) as error:await a.call('search_web_guides',{'query':'x'},1)
                assert not error.value.retryable and error.value.category=='PROVIDER_QUOTA'
            finally:await a.close()
        run(scenario())


def test_extract_all_failed_retains_usage_and_per_url_failure_audit():
    with server() as stub:
        stub.handler=lambda *args:(200,{'results':[],'failed_results':[{'url':'https://example.org/a','error':KEY}],'usage':{'credits':1}}, {})
        async def scenario():
            a=Tavily(KEY,base_url=stub.url,fixture=True)
            try:
                with pytest.raises(ProviderFailure) as error:await a.call('extract_web_content',{'urls':['https://example.org/a']},1)
                assert error.value.billing['credits']==1 and len(error.value.billing['failed_items'])==1
                assert KEY not in str(error.value.billing)
            finally:await a.close()
        run(scenario())


def test_optional_missing_credentials_are_not_startup_requirements():
    from app.providers.config import ProviderSettings
    settings=ProviderSettings(_env_file=None,llm_base_url='',llm_model='',llm_api_key='',tavily_api_key='',amap_web_service_key='')
    assert not any(settings.presence().values()) and settings.adapters()=={}


def test_known_outside_scope_place_is_not_admitted_for_missing_coordinate():
    with server() as stub:
        stub.handler=lambda *args:(200,{'status':'1','pois':[{'id':'OTHER','name':'Outside','adcode':'330200'}]}, {})
        async def scenario():
            a=Amap(KEY,base_url=stub.url,fixture=True)
            try:assert (await a.call('search_places',{'query':'x'},1)).status=='miss'
            finally:await a.close()
        run(scenario())


def test_long_extracted_text_reports_the_retained_excerpt_limit():
    with server() as stub:
        stub.handler=lambda *args:(200,{'results':[{'url':'https://example.org/a','raw_content':'x'*21000}],'failed_results':[]}, {})
        async def scenario():
            a=Tavily(KEY,base_url=stub.url,fixture=True)
            try:
                result=await a.call('extract_web_content',{'urls':['https://example.org/a']},1)
                assert len(result.data['items'][0]['content'])==20000
                assert result.data['items'][0]['content_truncated'] and 'content_tail' in result.data['items'][0]['missing_fields']
                assert result.billing['partial']
            finally:await a.close()
        run(scenario())
