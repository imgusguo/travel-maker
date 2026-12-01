"""Review probes. Run from the repository with the locked backend environment.

Requires isolated project PostgreSQL and Redis. The only model endpoint is a
loopback fixture. Prints observations as JSON and exits 1 on a contract mismatch.
"""
import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'backend'))

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from sqlalchemy import select

from app.auth.service import AuthService
from app.config import load_settings
from app.domain.contracts import TripRequirements, TripStop
from app.execution.executor import ToolExecutor
from app.persistence.database import transaction
from app.persistence.models import Usage
from app.providers.adapters import StructuredChat
from tests.persistence_support import Actor, CLEANED, CREATED, isolated_database, submission
from tests.provider_stub import server


class Count(BaseModel):
    model_config = ConfigDict(extra='forbid')
    count: int


def choice(value):
    return [{'finish_reason': 'stop', 'message': {'content': json.dumps(value)}}]


def cases():
    catalog = json.loads((ROOT / 'contracts/fixtures/p0-cases.json').read_text(encoding='utf-8'))
    trip = next(item['value'] for item in catalog['examples'] if item['id'] == 'itinerary')
    envelope = 'MODEL_INVALID_ENVELOPE'
    schema = 'MODEL_INVALID_SCHEMA'
    for value in (None, [], True):
        yield f'message_{type(value).__name__}', Count, [{'finish_reason': 'stop', 'message': value}], envelope
    yield 'empty_choices', Count, [], envelope
    yield 'string_integer', Count, choice({'count': '7'}), schema
    yield 'bool_integer', Count, choice({'count': True}), schema
    yield 'integer', Count, choice({'count': 7}), 'hit'
    yield 'requirements', TripRequirements, choice(trip['requirements']), 'hit'
    yield 'stop', TripStop, choice(trip['days'][0]['stops'][0]), 'hit'
    invalid_date = {**trip['requirements'], 'start_date': '2026-02-30'}
    yield 'invalid_calendar_date', TripRequirements, choice(invalid_date), schema


async def observe(auth, principal, run_id, stub):
    adapter = StructuredChat('FIXTURE_ONLY', stub.url, 'review-fixture', fixture=True)
    results = []
    async with ToolExecutor(auth, {'model': adapter}) as executor:
        context = executor.bind(principal, run_id)
        for name, model, choices, expected in cases():
            payload = {'choices': choices, 'model': 'review-fixture',
                       'usage': {'prompt_tokens': 12, 'completion_tokens': 8}}
            stub.handler = lambda *_: (200, payload, {})
            before = len(stub.requests)
            result = await executor.model(context, 'FIXTURE ' + name, model)
            wire = stub.requests[-1]['body']['response_format']['json_schema']
            assert wire['strict'] and wire['schema'] == model.model_json_schema()
            checker = Draft202012Validator(wire['schema'], format_checker=FormatChecker())
            observed = result.error.message if result.error else result.status
            with transaction(auth.engine) as session:
                row = session.scalars(select(Usage).where(
                    Usage.run_id == run_id, Usage.invocation_id == result.invocation_id)).one()
                session.expunge(row)
            item = {'case': name, 'expected': expected, 'observed': observed,
                    'status': result.status, 'error_code': result.error.code if result.error else None,
                    'candidate_null': result.candidate is None,
                    'http_requests': len(stub.requests) - before, 'usage_status': row.status,
                    'accepted': row.audit_json['accepted'], 'sent': row.audit_json['sent'],
                    'input_tokens': row.input_tokens, 'output_tokens': row.output_tokens}
            message = choices[0].get('message') if choices else None
            if isinstance(message, dict):
                source = json.loads(message['content'])
                item['source_schema_valid'] = checker.is_valid(source)
                if expected == 'hit':
                    assert item['source_schema_valid']
                    model.model_validate(source)
                    try:
                        model.model_validate(source, strict=True)
                        item['strict_python_error_fields'] = []
                    except ValidationError as error:
                        item['strict_python_error_fields'] = [
                            {'path': list(e['loc']), 'type': e['type']} for e in error.errors()]
                if result.status == 'hit':
                    assert result.candidate == source and checker.is_valid(result.candidate)
            accepted = result.status == 'hit'
            assert (row.model, result.model) == ('review-fixture', 'review-fixture')
            assert (result.input_tokens, result.output_tokens) == (row.input_tokens, row.output_tokens) == (12, 8)
            assert row.audit_json['accepted'] is accepted and row.audit_json['sent'] is True
            assert row.status == ('SUCCEEDED' if accepted else 'FAILED')
            assert accepted or (result.candidate is None and result.error.code == 'INVALID_RESPONSE')
            assert item['http_requests'] == 1
            item['matches_expected'] = observed == expected
            results.append(item)
    return results


def main():
    with isolated_database() as engine:
        settings = load_settings().model_copy(update={
            'app_env': 'test', 'database_url': SecretStr(engine.url.render_as_string(hide_password=False))})
        auth = AuthService(settings)
        prefix = 'tm:test:p006_review_' + uuid4().hex + ':'
        auth.prefix = auth.limits.prefix = prefix
        try:
            name = 'review_' + uuid4().hex[:12]
            password = 'FIXTURE review credential only'
            auth.register(name, password)
            principal, _ = auth.login(name, password, '198.51.100.181')
            with transaction(engine) as session:
                actor = Actor(principal.user_id, principal.session_digest)
                run_id = submission(session, actor, content='FIXTURE review').run_id
            with server() as stub:
                results = asyncio.run(observe(auth, principal, run_id, stub))
        finally:
            keys = list(auth.redis.scan_iter(match=prefix + '*'))
            if keys:
                auth.redis.delete(*keys)
            redis_clean = not list(auth.redis.scan_iter(match=prefix + '*'))
            auth.close()
    database_clean = bool(CREATED) and sorted(CREATED) == sorted(CLEANED)
    print(json.dumps({'cases': results, 'redis_clean': redis_clean, 'database_clean': database_clean,
                      'live_provider_calls': 0}, ensure_ascii=False, indent=2))
    return int(not (redis_clean and database_clean and all(r['matches_expected'] for r in results)))


if __name__ == '__main__':
    sys.exit(main())
