"""C22/C23 real loopback HTTP probes; C24 points at real Redis assertions.

Never updates original scenario execution_status or calls external providers.
"""
import argparse
import asyncio
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from app.providers.adapters import Amap,Tavily
from app.providers.http import ProviderFailure
from tests.provider_stub import server


async def probe(stub):
    amap=Amap('FIXTURE-key',base_url=stub.url,fixture=True)
    web=Tavily('FIXTURE-key',base_url=stub.url,fixture=True)
    try:
        stub.handler=lambda *args:(200,{'status':'1','infocode':'10000','pois':[]},{})
        miss=await amap.call('search_places',{'query':'FIXTURE no match'},1)
        assert miss.status=='miss'
        stub.handler=lambda *args:(200,{'status':'0','infocode':'10004','info':'FIXTURE QPS'}, {})
        try:await amap.call('search_places',{'query':'FIXTURE fault'},1)
        except ProviderFailure as error:
            assert error.code=='RATE_LIMITED';failure={'observation':'error','code':error.code,'category':error.category}
        else:raise AssertionError('Business error became successful lookup')
        stub.handler=None
        partial=await web.call('extract_web_content',{'urls':['https://example.org/public','https://example.org/restricted']},1)
        assert partial.status=='hit' and [x['status'] for x in partial.data['items']]==['hit','error']
        return {'P0-C22':{'stub_http':'PASS','miss':miss.status,'fault':failure,'absence_claimed':False,
                         'live':'PARTIAL','boundary':'Real hit tested separately; no extra paid forced-miss/fault queries'},
                'P0-C23':{'stub_http':'PASS','available_evidence_kept':True,'per_url_status':['hit','error'],
                         'private_access_claimed':False,'live':'PARTIAL','boundary':'Live public extract succeeds; Ctrip request timed out; Xiaohongshu/Qunar body not verified'}}
    finally:await amap.close();await web.close()


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--evidence',required=True,type=Path);args=parser.parse_args()
    with server() as stub:cases=asyncio.run(probe(stub))
    proof_path=ROOT/'docs/validation/p0-06/postgresql-redis-tests.json'
    proof=json.loads(proof_path.read_text(encoding='utf-8'))
    name='tests/test_execution.py::test_real_chain_cache_evidence_scope_and_route_mapping'
    found=next(x for x in proof['tests'] if x['test']==name and x['phase']=='call')
    assert proof['pytest_exit']==0 and found['outcome']=='passed'
    cases['P0-C24']={'real_redis':'PASS','test':name,'observed_at_unchanged':True,'expires_at_unchanged':True,
                     'new_owned_evidence_id':True,'external_facts':'FIXTURE, real Redis runtime only'}
    result={'result':'PASS','scope':'C22/C23 stub versus live boundaries; C24 real Redis; not full planning acceptance',
            'original_execution_status':'NOT_RUN unchanged','excluded_full_business':['P0-C25','P0-C27','P0-C28'],'cases':cases}
    args.evidence.parent.mkdir(parents=True,exist_ok=True);args.evidence.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('Execution scenario probes PASS; original fixtures unchanged')


if __name__=='__main__':main()
