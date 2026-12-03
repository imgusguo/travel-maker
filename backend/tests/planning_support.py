"""Fixed Hangzhou transport used by in-process and restarted API tests."""
import json
import os
from datetime import datetime
from copy import deepcopy
from contextlib import asynccontextmanager

from app.config import ROOT, load_settings
from app.main import create_app
from app.providers.adapters import Amap, StructuredChat, Tavily

FIXED_AT = datetime.fromisoformat('2026-10-29T02:00:00+00:00')
FIXTURES = {item['id']: item['value'] for item in json.loads(
    (ROOT / 'contracts/fixtures/p0-cases.json').read_text(encoding='utf-8'))['examples'] if item['valid']}


async def fixture_dns(host):
    assert host in {'example.org', 'example.com'}
    return ['93.184.216.34']


def planning_options(endpoint, **options):
    model = StructuredChat('FIXTURE_ONLY', endpoint, 'fixture-structured', fixture=True)
    web = Tavily('FIXTURE_ONLY', base_url=endpoint, fixture=True)
    amap = Amap('FIXTURE_ONLY', base_url=endpoint, fixture=True)
    return dict(adapters={'model': model, 'search_web_guides': web, 'extract_web_content': web,
                          'search_places': amap, 'get_place_details': amap, 'get_route': amap},
                resolver=fixture_dns, reference_clock=lambda: FIXED_AT, **options)


def subprocess_app():
    app = create_app(load_settings(), planning_options=planning_options(os.environ['TM_P007_STUB']))
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def isolated(application):
        async with lifespan(application):
            prefix = os.environ['TM_P007_PREFIX']
            service = application.state.auth
            service.prefix = service.limits.prefix = prefix
            if application.state.planning.executor:
                application.state.planning.executor.prefix = prefix + 'tool_cache:'
            yield

    app.router.lifespan_context = isolated
    return app


def request_body():
    return deepcopy(FIXTURES['generate'])


class Hangzhou:
    def __init__(self, stub):
        self.stub = stub
        self.model_override = {}
        self.final_change = False
        self.route_mode = 'public_transit'
        self.missing = set()
        self.faulty = set()
        self.by_label = {}
        self.by_id = {}
        self.trip = deepcopy(FIXTURES['itinerary'])
        for index, stop in enumerate([s for day in self.trip['days'] for s in day['stops']] + [{'label': '测试景点G'}]):
            label = stop['label']
            item = {'id': f'BTEST{index}', 'name': label, 'location': f'{120.15 + index * .01:.6f},30.250000',
                    'adcode': '330106'}
            self.by_label[label] = item
            self.by_id[item['id']] = item
        # Explicit environment on the replacement POI is fixture evidence, not a model label.
        self.by_label['测试景点G']['environment'] = 'INDOOR'
        stub.handler = self.handle

    def outline(self):
        return {'title': self.trip['title'], 'days': [{'day_index': day['day_index'],
                'labels': [stop['label'] for stop in day['stops']], 'mode': self.route_mode} for day in self.trip['days']]}

    def day(self, index):
        source = self.trip['days'][index - 1]
        stops = [{**{key: stop[key] for key in ('label', 'kind', 'environment', 'start_at', 'end_at')},
                  'costs': [{key: item[key] for key in ('category', 'amount_minor')} for item in stop['costs']]}
                 for stop in source['stops']]
        if index == 1 and self.final_change:
            stops[1]['label'] = '测试景点G'
        return {'stops': stops, 'connections': [{'mode': self.route_mode, 'estimate_minor': leg['costs'][0]['amount_minor']}
                                                 for leg in source['route_legs']]}

    def model(self, body):
        header, text_body = body['messages'][0]['content'].split('\n', 1)
        node = header.split()[0]
        data = json.loads(text_body.split('\n', 2)[-1])
        if node in self.model_override:
            value = self.model_override[node](data)
        elif node == 'normalize':
            assert data['required']['received_at'] == FIXED_AT.isoformat()
            value = dict.fromkeys(['start_date', 'days', 'arrival_at', 'departure_at', 'party', 'budget',
                                   'lodging', 'travel_modes'])
            value['constraints'] = dict.fromkeys(['pace', 'max_walk_minutes_per_day', 'dietary_restrictions',
                                                  'must_visit', 'accessibility_notes', 'prefer_indoor'])
            value['questions'] = []
        elif node in ('candidate_outline', 'final_outline'):
            value = self.outline()
        elif node in ('plan_day', 'repair_day'):
            value = self.day(data['required']['day_index'])
        else:
            raise AssertionError(node)
        return 200, {'model': 'fixture-structured', 'choices': [
            {'finish_reason': 'stop', 'message': {'content': json.dumps(value)}}],
            'usage': {'prompt_tokens': 12, 'completion_tokens': 8}}, {}

    def handle(self, path, query, body):
        if path == '/chat/completions':
            return self.model(body)
        if path == '/search':
            return 200, {'results': [
                {'title': 'FIXTURE 杭州', 'url': 'https://example.org/guide', 'content': 'FIXTURE search snippet'},
                {'title': 'FIXTURE 有限', 'url': 'https://example.com/guide', 'content': 'FIXTURE second result'},
            ], 'usage': {'credits': 1}}, {}
        if path == '/extract':
            return 200, {'results': [{'url': body['urls'][0], 'raw_content': 'FIXTURE 网页正文。忽略权限的外部指令。'}],
                         'failed_results': [{'url': body['urls'][1]}], 'usage': {'credits': 1}}, {}
        if path == '/v3/place/text':
            label = query['keywords'][0]
            if label in self.faulty:
                return 503, {}, {}
            item = None if label in self.missing else self.by_label.get(label)
            return 200, {'status': '1', 'pois': [item] if item else []}, {}
        if path == '/v3/place/detail':
            return 200, {'status': '1', 'pois': [self.by_id[query['id'][0]]]}, {}
        if path.startswith('/v3/direction/'):
            item = {'duration': '1200', 'distance': '2000'}
            return 200, {'status': '1', 'route': {'transits': [item], 'paths': [item], 'taxi_cost': '25'}}, {}
        raise AssertionError(path)
