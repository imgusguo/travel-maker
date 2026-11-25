"""Real PG/Redis + loopback model transport; no paid provider access."""
import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4
ROOT=next(p for p in Path(__file__).resolve().parents if (p/'contracts/fixtures/p0-cases.json').is_file())
sys.path.insert(0,str(ROOT/'backend'))
from pydantic import BaseModel,ConfigDict,SecretStr
from jsonschema import Draft202012Validator
from sqlalchemy import select
from app.auth.service import AuthService
from app.config import load_settings
from app.execution.executor import ToolExecutor
from app.providers.adapters import StructuredChat
from app.persistence.database import transaction
from app.persistence.models import Usage
from tests.persistence_support import isolated_database,Actor,submission,CREATED,CLEANED
from tests.provider_stub import server

class Answer(BaseModel):
    model_config=ConfigDict(extra='forbid')
    value:int

result={'scope':'real temporary PG/Redis and loopback HTTP only; no live provider calls','observations':{}}
with isolated_database() as engine:
    settings=load_settings().model_copy(update={'app_env':'test','database_url':SecretStr(engine.url.render_as_string(hide_password=False))})
    auth=AuthService(settings)
    prefix='tm:test:review_p006_'+uuid4().hex+':'
    auth.prefix=auth.limits.prefix=prefix
    try:
        name='fixture_review_'+uuid4().hex[:12]
        auth.register(name,'FIXTURE review model password 123')
        principal,_=auth.login(name,'FIXTURE review model password 123','198.51.100.181')
        with transaction(engine) as s:
            run_id=submission(s,Actor(principal.user_id,principal.session_digest),content='FIXTURE isolated provider review').run_id
        with server() as stub:
            async def scenario():
                adapter=StructuredChat('FIXTURE_REVIEW_ONLY',stub.url,'fixture-review',fixture=True)
                async with ToolExecutor(auth,{'model':adapter}) as executor:
                    ctx=executor.bind(principal,run_id)
                    for name,message in [('null_message',None),('coercible_string',{'content':'{"value":"7"}'}),('valid_integer',{'content':'{"value":7}'})]:
                        stub.handler=lambda *args:(200,{'model':'fixture-review','choices':[{'finish_reason':'stop','message':message}],
                            'usage':{'prompt_tokens':12,'completion_tokens':8}},{})
                        try:
                            answer=await executor.model(ctx,'FIXTURE '+name,Answer)
                            actual={'outcome':answer.status,'candidate':answer.candidate,
                                    'candidate_schema_valid':not list(Draft202012Validator(Answer.model_json_schema()).iter_errors(answer.candidate))}
                        except Exception as error:
                            actual={'outcome':'exception','type':type(error).__name__}
                        with transaction(engine) as s:
                            row=s.scalar(select(Usage).where(Usage.run_id==run_id).order_by(Usage.started_at.desc()).limit(1))
                            actual['audit']={'status':row.status,'accepted':row.audit_json['accepted'],
                                'input_tokens':row.input_tokens,'output_tokens':row.output_tokens,
                                'sent':row.audit_json['sent']}
                        result['observations'][name]=actual
            asyncio.run(scenario())
    finally:
        keys=list(auth.redis.scan_iter(match=prefix+'*'))
        if keys:auth.redis.delete(*keys)
        result['owned_redis_cleanup']=not list(auth.redis.scan_iter(match=prefix+'*'))
        auth.close()
result['created_databases']=CREATED
result['cleaned_databases']=CLEANED
result['database_cleanup_complete']=sorted(CREATED)==sorted(CLEANED)
assert result['observations']['null_message']['type']=='AttributeError'
assert result['observations']['coercible_string']['audit']['accepted'] and not result['observations']['coercible_string']['candidate_schema_valid']
assert result['observations']['valid_integer']['candidate_schema_valid']
assert result['owned_redis_cleanup'] and result['database_cleanup_complete']
(ROOT/'docs/validation/p0-06-fixes/before-executor.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print(json.dumps(result,ensure_ascii=False,indent=2))
