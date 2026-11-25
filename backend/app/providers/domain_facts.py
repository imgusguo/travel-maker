"""Map accepted owned evidence into pure P0-05 facts without inventing fields."""
from app.domain.facts import Facts


def route_facts(result,from_place,to_place,day,*,data_origin):
    if result.status!='hit' or result.evidence_id is None: return Facts()
    data=result.data
    if (result.source!='amap' or from_place.get('provider')!='amap' or to_place.get('provider')!='amap'
            or from_place.get('place_id')!=data.get('from_place_id') or to_place.get('place_id')!=data.get('to_place_id')
            or str(day)!=data.get('date')): return Facts()
    duration=data.get('duration_minutes')
    return Facts.model_validate({'evidence':[{'evidence_id':result.evidence_id,'source':result.source,
        'places':[from_place,to_place],'date':day,'collected_at':result.observed_at,'expires_at':result.expires_at,
        'status':'HIT','data_origin':data_origin}],
        'routes':[{'from_place':from_place,'to_place':to_place,'date':day,'mode':data['mode'],
            'duration_minutes':duration,'status':data.get('status') if data.get('status') in ('KNOWN','UNKNOWN','CONFLICT') else 'UNKNOWN','evidence_ids':[result.evidence_id]}]})


def opening_unknown(result,place,day,*,data_origin):
    if result.status!='hit' or result.evidence_id is None: return Facts()
    if result.source!='amap' or place.get('provider')!='amap' or not any(x.get('place_id')==place.get('place_id') for x in result.data.get('items',[])):
        return Facts()
    return Facts.model_validate({'evidence':[{'evidence_id':result.evidence_id,'source':result.source,'places':[place],
        'date':day,'collected_at':result.observed_at,'expires_at':result.expires_at,'status':'HIT','data_origin':data_origin}],
        'openings':[{'place_ref':place,'date':day,'status':'UNKNOWN','windows':[],'evidence_ids':[result.evidence_id]}]})
