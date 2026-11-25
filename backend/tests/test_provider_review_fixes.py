"""R01/R02 expected behavior, loopback only; real scoped PG/Redis chain."""
import asyncio
import json
import pytest
from pydantic import BaseModel,ConfigDict
from jsonschema import Draft202012Validator
from app.providers.adapters import StructuredChat
from app.providers.http import ProviderFailure
from app.execution.contracts import Policy,ExecutionRejected
from tests.provider_stub import server
from tests.test_execution import execution_env,rows

class Nested(BaseModel):
    model_config=ConfigDict(extra='forbid')
    count:int
class Answer(BaseModel):
    model_config=ConfigDict(extra='forbid')
    value:int
    flag:bool
    nested:Nested
    items:list[int]

GOOD={'value':7,'flag':True,'nested':{'count':2},'items':[1,2]}
def envelope(content=GOOD):
    return {'model':'fixture-review','usage':{'prompt_tokens':12,'completion_tokens':8},
            'choices':[{'finish_reason':'stop','message':{'content':json.dumps(content)}}]}
def cases():
    result=[]
    for name,value in [('null',None),('list',[]),('bool',True),('string','bad'),('missing','MISSING')]:
        raw=envelope()
        if value=='MISSING':del raw['choices'][0]['message']
        else:raw['choices'][0]['message']=value
        result.append(('message_'+name,raw,'MODEL_INVALID_ENVELOPE'))
    for name,value in [('missing','MISSING'),('empty',[]),('null',None),('object',{}),('bool',True),('string','bad'),('choice_null',[None]),('choice_list',[[]]),('choice_bool',[True])]:
        raw=envelope()
        if value=='MISSING':del raw['choices']
        else:raw['choices']=value
        result.append(('choices_'+name,raw,'MODEL_INVALID_ENVELOPE'))
    for field,values in [('value',['7',True,7.5,7.0,None]),('flag',['true',1,0]),('nested',[{'count':'2'},{'count':True},{'count':2,'extra':1},{}]),('items',[[1,'2'],[True],[1.5]])]:
        for i,value in enumerate(values):
            candidate={**GOOD,field:value};result.append((field+str(i),envelope(candidate),'MODEL_INVALID_SCHEMA'))
    result.append(('extra',envelope({**GOOD,'extra':1}),'MODEL_INVALID_SCHEMA'))
    result.append(('missing',envelope({k:v for k,v in GOOD.items() if k!='value'}),'MODEL_INVALID_SCHEMA'))
    result.append(('valid',envelope(),None))
    result.append(('valid_false',envelope({**GOOD,'flag':False,'value':-2,'items':[]}),None))
    return result
CASES=cases()

@pytest.mark.parametrize('name,payload,category',CASES,ids=[x[0] for x in CASES])
def test_adapter_expected(name,payload,category):
    async def scenario(stub):
        stub.handler=lambda *args:(200,payload,{})
        adapter=StructuredChat('FIXTURE_ONLY',stub.url,'fixture-review',fixture=True)
        try:
            params={'prompt':'FIXTURE','max_output_tokens':128,'schema':Answer.model_json_schema(),'output_model':Answer}
            if category:
                with pytest.raises(ProviderFailure) as exc:await adapter.call('model',params,2)
                assert (exc.value.code,exc.value.category)==('INVALID_RESPONSE',category)
                assert (exc.value.input_tokens,exc.value.output_tokens,exc.value.model)==(12,8,'fixture-review')
            else:
                observation=await adapter.call('model',params,2)
                assert observation.data==json.loads(payload['choices'][0]['message']['content'])
                Draft202012Validator(Answer.model_json_schema()).validate(observation.data)
        finally:await adapter.close()
    with server() as stub:asyncio.run(scenario(stub))

@pytest.mark.parametrize('name,payload,category',CASES,ids=[x[0] for x in CASES])
def test_real_executor_expected(execution_env,name,payload,category):
    auth,p,r,stub,factory,_=execution_env
    stub.handler=lambda *args:(200,payload,{})
    async def scenario():
        async with factory(Policy(model=1)) as ex:
            ctx=ex.bind(p,r);result=await ex.model(ctx,'FIXTURE '+name,Answer)
            assert (result.input_tokens,result.output_tokens)==(12,8)
            if category:
                assert result.status=='error' and result.candidate is None
                assert (result.error.code,result.error.message)==('INVALID_RESPONSE',category)
            else:
                assert result.status=='hit'
                Draft202012Validator(Answer.model_json_schema()).validate(result.candidate)
            with pytest.raises(ExecutionRejected) as err:await ex.model(ctx,'FIXTURE new request',Answer)
            assert err.value.code=='BUDGET_EXHAUSTED'
    asyncio.run(scenario())
    audit=rows(auth,r);assert len(audit)==1 and len(stub.requests)==1
    row=audit[0]
    assert row.status==('FAILED' if category else 'SUCCEEDED')
    assert row.audit_json['accepted']==(category is None)
    assert row.input_tokens==12 and row.output_tokens==8
    assert row.reserved_input_tokens>0 and row.reserved_output_tokens>0

@pytest.mark.parametrize('usage',[None,{}, {'prompt_tokens':True,'completion_tokens':-1},{'prompt_tokens':'bad','completion_tokens':None}])
def test_invalid_usage_preserves_reservation(execution_env,usage):
    auth,p,r,stub,factory,_=execution_env
    payload=envelope();payload['usage']=usage;payload['choices'][0]['message']=None
    stub.handler=lambda *args:(200,payload,{})
    async def scenario():
        async with factory(Policy(input_tokens=5000,output_tokens=128,max_output_tokens=128)) as ex:
            ctx=ex.bind(p,r)
            result=await ex.model(ctx,'FIXTURE unknown usage',Answer)
            assert result.status=='error' and result.input_tokens is None and result.output_tokens is None
            with pytest.raises(ExecutionRejected):await ex.model(ctx,'FIXTURE next',Answer)
    asyncio.run(scenario())
    row=rows(auth,r)[0]
    assert row.input_tokens is None and row.output_tokens is None
    assert row.reserved_output_tokens==128 and row.audit_json['accepted'] is False
