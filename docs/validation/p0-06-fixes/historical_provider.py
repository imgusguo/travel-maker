"""Independent loopback HTTP probes; no credentials or external requests."""
import asyncio
import json
import sys
from pathlib import Path
from pydantic import BaseModel,ConfigDict,ValidationError
from jsonschema import Draft202012Validator
ROOT=next(p for p in Path(__file__).resolve().parents if (p/'contracts/fixtures/p0-cases.json').is_file())
sys.path.insert(0,str(ROOT/'backend'))
from app.providers.adapters import StructuredChat
from app.providers.http import ProviderFailure
from tests.provider_stub import server

class Answer(BaseModel):
    model_config=ConfigDict(extra='forbid')
    value:int

async def probe(stub,payload):
    stub.handler=lambda *args:(200,payload,{})
    adapter=StructuredChat('FIXTURE_REVIEW_ONLY',stub.url,'fixture-review',fixture=True)
    try:
        result=await adapter.call('model',{'prompt':'FIXTURE review','max_output_tokens':16,
            'schema':Answer.model_json_schema(),'output_model':Answer},2)
        errors=list(Draft202012Validator(Answer.model_json_schema()).iter_errors(result.data))
        return {'outcome':result.status,'candidate':result.data,'candidate_schema_valid':not errors,
                'candidate_schema_errors':[e.message for e in errors]}
    except ProviderFailure as error:
        return {'outcome':'ProviderFailure','code':error.code,'category':error.category}
    except Exception as error:
        return {'outcome':'unclassified_exception','type':type(error).__name__}
    finally:await adapter.close()

results={}
with server() as stub:
    for name,message in [('null_message',None),('list_message',[]),('boolean_message',True)]:
        results[name]=asyncio.run(probe(stub,{'model':'fixture-review','choices':[{'finish_reason':'stop','message':message}],
            'usage':{'prompt_tokens':12,'completion_tokens':8}}))
    for name,value in [('valid_integer',7),('coercible_string','7')]:
        results[name]=asyncio.run(probe(stub,{'model':'fixture-review','choices':[{'finish_reason':'stop',
            'message':{'content':json.dumps({'value':value})}}],
            'usage':{'prompt_tokens':12,'completion_tokens':8}}))
result={'scope':'loopback HTTP only, no live providers','observations':results}
(ROOT/'docs/validation/p0-06-fixes/before-provider.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print(json.dumps(result,ensure_ascii=False,indent=2))
