"""P0-08 public workflow with an isolated PG/Redis and loopback providers."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.execution.ledger import utcnow
from app.persistence.database import transaction
from app.persistence.models import Artifact, Evidence, IdempotencyRecord, Message, Proposal, RunEvent, Trip, TripRevision, Usage
from app.persistence.repositories import UserResources
from app.planning import pipeline, proposals
from app.planning.proposals import proposal_hash
from tests.planning_support import FIXTURES
from tests.test_planning import api, auth, poll, rows, submit, thread, validate


def create_base(client, headers):
    tid = thread(client, headers)
    run_id = submit(client, headers, tid)['run_id']
    done = poll(client, headers, run_id)
    assert done['status'] == 'SUCCEEDED', done.get('error')
    trip_id = done['result']['trip_id']
    revision = client.get(f'/api/trips/{trip_id}', headers=headers).json()
    assert revision['revision'] == 1
    return tid, trip_id, revision


def modify_body(trip_id, version=1, days=None):
    return {**FIXTURES['modify_day2'], 'client_message_id': str(uuid4()), 'trip_id': trip_id,
            'expected_revision': version, 'target_days': days or [2], 'text': '把第二天上午改为室内活动。'}


def indoor_model(fixture, *, day=2, label='测试景点G', estimate=1500):
    def edit(data):
        assert data['required']['day_index'] == day
        first = data['required']['stops'][0]
        return {'replacements': [{**{key: first[key] for key in ('stop_id', 'kind', 'start_at', 'end_at')},
            'label': label, 'environment': 'INDOOR', 'costs': [{'category': 'attractions', 'amount_minor': estimate}]}],
            'questions': []}
    fixture.model_override['modify_day'] = edit


def create_proposal(client, headers, tid, trip_id):
    run_id = submit(client, headers, tid, modify_body(trip_id))['run_id']
    done = poll(client, headers, run_id)
    assert done['status'] == 'SUCCEEDED', done.get('error')
    proposal = client.get(f"/api/proposals/{done['result']['proposal_id']}", headers=headers)
    assert proposal.status_code == 200
    assert proposal.headers['cache-control'] == 'no-store'
    value = proposal.json()
    validate('Proposal', {key: item for key, item in value.items() if key != 'diff_json'})
    return value


def confirm(client, headers, proposal, *, key=None, body=None):
    if body is None:
        body = {'expected_revision': proposal['base_revision'], 'content_hash': proposal['content_hash']}
    return client.post(f"/api/proposals/{proposal['proposal_id']}/confirm",
                       headers={**headers, 'Idempotency-Key': key or str(uuid4())}, json=body)


def state(engine, proposal):
    run_id, proposal_id = proposal['source_run_id'], UUID(proposal['proposal_id'])
    with transaction(engine) as session:
        row = session.get(Proposal, proposal_id)
        trip = session.get(Trip, row.trip_id)
        return {'proposal': row.status, 'confirmed': row.confirmed_revision, 'current': trip.current_revision,
            'versions': [(r.revision, r.submission_key) for r in session.scalars(select(TripRevision).where(
                TripRevision.trip_id == row.trip_id).order_by(TripRevision.revision))],
            'messages': [m.emission_key for m in session.scalars(select(Message).where(
                Message.run_id == UUID(run_id)).order_by(Message.sequence))],
            'events': [e.type for e in session.scalars(select(RunEvent).where(
                RunEvent.run_id == UUID(run_id)).order_by(RunEvent.sequence))],
            'usage': len(list(session.scalars(select(Usage).where(Usage.run_id == UUID(run_id))))),
            'artifacts': sorted(a.kind for a in session.scalars(select(Artifact).where(Artifact.run_id == UUID(run_id)))),
            'idempotency_responses': len(list(session.scalars(select(IdempotencyRecord).where(
                IdempotencyRecord.resource_id == proposal_id))))}


def test_hangzhou_modify_and_confirm(persistence_engine):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip_id, initial = create_base(client, headers)
        indoor_model(fixture)
        request_index = len(fixture.stub.requests)
        proposal = create_proposal(client, headers, tid, trip_id)
        assert proposal['status'] == 'READY' and proposal['impact_days'] == [2]
        assert client.get(f'/api/trips/{trip_id}', headers=headers).json() == initial
        before, after = initial['itinerary'], proposal['itinerary']
        assert after['data_origin'] == 'FIXTURE'
        assert after['requirements'] == before['requirements']
        assert after['days'][0] == before['days'][0] and after['days'][2] == before['days'][2]
        old_day, new_day = before['days'][1], after['days'][1]
        assert new_day['stops'][0]['stop_id'] == old_day['stops'][0]['stop_id']
        assert new_day['stops'][1] == old_day['stops'][1]
        assert new_day['stops'][0]['label'] == '测试景点G'
        assert new_day['stops'][0]['environment'] == 'INDOOR'
        assert new_day['route_legs'][0]['leg_id'] == old_day['route_legs'][0]['leg_id']
        assert new_day['route_legs'][0]['evidence_ids'] != old_day['route_legs'][0]['evidence_ids']
        assert new_day['route_legs'][0]['costs'][0]['status'] == 'UNKNOWN'
        diff = proposal['diff_json']
        assert diff['days'] == [{'day_index': 2, 'before': old_day, 'after': new_day}]
        assert diff['estimated_delta'] == {'direction': 'DECREASE', 'amount_minor': 4500}
        assert 'BUDGET_INCOMPLETE' in diff['issue_codes']
        assert proposal['verification_report']['fact_status'] == 'PARTIAL'
        new_requests = fixture.stub.requests[request_index:]
        assert any(r['path'] == '/v3/place/text' and r['query']['keywords'] == ['测试景点G'] for r in new_requests)
        assert len([r for r in new_requests if r['path'].startswith('/v3/direction/')]) == 1

        pg_ready = state(persistence_engine, proposal)
        assert pg_ready['versions'] == [(1, 'create_draft')]
        assert pg_ready['messages'] == [None, 'proposal_ready']
        assert pg_ready['events'][-3:] == ['verification.completed', 'proposal.ready', 'run.completed']
        assert pg_ready['usage'] > 0 and 'PROPOSAL' in pg_ready['artifacts']
        length = len(fixture.stub.requests)
        confirmed = confirm(client, headers, proposal)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json() == {'trip_id': trip_id, 'revision': 2, 'proposal_id': proposal['proposal_id']}
        assert len(fixture.stub.requests) == length
        versions = client.get(f'/api/trips/{trip_id}/revisions', headers=headers).json()['items']
        assert {row['revision'] for row in versions} == {1, 2}
        assert client.get(f'/api/trips/{trip_id}/revisions/1', headers=headers).json() == initial
        now = client.get(f'/api/trips/{trip_id}', headers=headers).json()
        assert now['revision'] == 2 and now['itinerary'] == after
        assert now['verification_report'] == proposal['verification_report']
        pg_done = state(persistence_engine, proposal)
        assert pg_done['versions'] == [(1, 'create_draft'), (2, f"confirm:{proposal['proposal_id']}")]
        assert pg_done['messages'] == [None, 'proposal_ready', f"confirm:{proposal['proposal_id']}"]
        assert pg_done['proposal'] == 'CONFIRMED' and pg_done['confirmed'] == pg_done['current'] == 2
        assert pg_done['usage'] == pg_ready['usage'] and pg_done['events'] == pg_ready['events']
        with transaction(persistence_engine) as session:
            revision = session.scalar(select(TripRevision).where(TripRevision.trip_id == UUID(trip_id),
                                                                 TripRevision.revision == 2))
            assert revision.source_run_id == UUID(proposal['source_run_id']) and revision.evidence_ids
            evidence_ids = [str(item) for item in revision.evidence_ids]
        output = os.environ.get('TM_P008_EVIDENCE')
        if output:
            Path(output).write_text(json.dumps({'trip_id': trip_id, 'run_id': proposal['source_run_id'],
                'proposal_id': proposal['proposal_id'], 'content_hash': proposal['content_hash'],
                'revised_stop_id': new_day['stops'][0]['stop_id'], 'impacted_days': proposal['impact_days'],
                'confirm': confirmed.json(), 'revision_evidence_ids': evidence_ids,
                'cost_diff': diff['cost_summary'], 'issues': diff['issue_codes'],
                'pg_ready': pg_ready, 'pg_confirmed': pg_done,
                'confirm_provider_calls': 0, 'live_provider_calls': 0}, indent=2, ensure_ascii=False) + '\n')


@pytest.mark.parametrize('delivery', ['double_click', 'lost_response'])
def test_proposal_retries_and_competing_base(persistence_engine, delivery):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip_id, _ = create_base(client, headers)
        indoor_model(fixture)
        first = create_proposal(client, headers, tid, trip_id)
        second = create_proposal(client, headers, tid, trip_id)
        assert first['proposal_id'] != second['proposal_id']
        before = len(fixture.stub.requests)
        key = str(uuid4())
        barrier = Barrier(2)

        def double_click(_):
            barrier.wait(timeout=5)
            return confirm(client, headers, first, key=key)

        if delivery == 'double_click':
            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = list(executor.map(double_click, range(2)))
            assert [response.status_code for response in responses] == [200, 200]
            expected = responses[0].json()
            assert responses[1].json() == expected
        else:
            # Discard the response before inspecting it, then recover using the same key.
            confirm(client, headers, first, key=key)
            assert state(persistence_engine, first)['confirmed'] == 2
            response = confirm(client, headers, first, key=key)
            assert response.status_code == 200
            expected = response.json()
        assert confirm(client, headers, first, key=key).json() == expected
        assert confirm(client, headers, first).json() == expected  # distinct key, same business action
        conflicting_key = confirm(client, headers, first, key=key,
            body={'expected_revision': 1, 'content_hash': '0' * 64})
        assert conflicting_key.status_code == 409
        assert conflicting_key.json()['error']['code'] == 'IDEMPOTENCY_CONFLICT'
        stale = confirm(client, headers, second)
        assert stale.status_code == 409 and stale.json()['error']['code'] == 'REVISION_CONFLICT'
        assert submit(client, headers, tid, modify_body(trip_id), expected=409)['error']['code'] == 'REVISION_CONFLICT'
        assert len(fixture.stub.requests) == before
        done = state(persistence_engine, first)
        assert done['current'] == 2 and len(done['versions']) == 2 and len(done['messages']) == 3
        assert done['idempotency_responses'] == 2
        assert state(persistence_engine, second)['proposal'] == 'READY'


def test_fixture_proposal_hash_agrees_with_contract():
    proposal = FIXTURES['proposal']
    assert proposal_hash(proposal['trip_id'], proposal['base_revision'], proposal['itinerary'],
        proposal['verification_report'], proposal['impact_days'], datetime.fromisoformat(proposal['expires_at'])) == proposal['content_hash']


@pytest.mark.parametrize('condition,code', [
    ('wrong_hash', 'REVISION_CONFLICT'), ('wrong_base', 'REVISION_CONFLICT'),
    ('expired', 'PROPOSAL_EXPIRED'), ('hard_conflict', 'PROPOSAL_BLOCKED'),
    ('unknown', None), ('foreign', 'NOT_FOUND'), ('csrf', 'FORBIDDEN'),
])
def test_confirmation_guards(persistence_engine, monkeypatch, condition, code):
    with api(persistence_engine) as (client, origin, fixture, _):
        owner = auth(client, origin)
        tid, trip_id, _ = create_base(client, owner)
        indoor_model(fixture)
        if condition in ('hard_conflict', 'unknown'):
            verify = pipeline.verify

            def report_boundary(*args, **kwargs):
                report = verify(*args, **kwargs)
                report.fact_status = 'CONFLICT' if condition == 'hard_conflict' else 'UNKNOWN'
                return report

            monkeypatch.setattr(pipeline, 'verify', report_boundary)
        proposal = create_proposal(client, owner, tid, trip_id)
        body = {'expected_revision': 1, 'content_hash': proposal['content_hash']}
        if condition == 'wrong_hash':
            body['content_hash'] = 'f' * 64
        if condition == 'wrong_base':
            body['expected_revision'] = 2
        if condition == 'expired':
            after_expiry = datetime.fromisoformat(proposal['expires_at']) + timedelta(seconds=1)
            monkeypatch.setattr(proposals, 'utcnow', lambda: after_expiry)
            path = f"/api/proposals/{proposal['proposal_id']}"
            assert client.get(path, headers=owner).json()['status'] == 'EXPIRED'

        headers = owner
        if condition == 'foreign':
            headers = auth(client, origin)
            assert client.get(f"/api/proposals/{proposal['proposal_id']}", headers=headers).status_code == 404
            other_tid = thread(client, headers)
            assert submit(client, headers, other_tid, modify_body(trip_id), expected=404)['error']['code'] == 'NOT_FOUND'
        if condition == 'csrf':
            headers = {key: value for key, value in owner.items() if key != 'X-CSRF-Token'}

        count = len(fixture.stub.requests)
        ready = state(persistence_engine, proposal)
        response = confirm(client, headers, proposal, body=body)
        if code is None:
            assert response.status_code == 200, response.text
            assert state(persistence_engine, proposal)['confirmed'] == 2
        else:
            assert response.status_code == {'NOT_FOUND': 404, 'FORBIDDEN': 403}.get(code, 409)
            assert response.json()['error']['code'] == code
            assert state(persistence_engine, proposal) == ready
        assert len(fixture.stub.requests) == count


@pytest.mark.parametrize('day,label,amount,issue', [
    (2, '测试景点B', 350000, 'DUPLICATE_PLACE'),
    (1, '测试景点G', 1500, 'MUST_VISIT_MISSING'),
])
def test_c31_whole_trip_recheck_blocks_confirm(persistence_engine, day, label, amount, issue):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip_id, _ = create_base(client, headers)
        indoor_model(fixture, day=day, label=label, estimate=amount)
        run_id = submit(client, headers, tid, modify_body(trip_id, days=[day]))['run_id']
        done = poll(client, headers, run_id)
        assert done['status'] == 'SUCCEEDED', done.get('error')
        proposal = client.get(f"/api/proposals/{done['result']['proposal_id']}", headers=headers).json()
        report = proposal['verification_report']
        assert report['structure_status'] == 'FAIL'
        codes = {item['rule_code'] for item in report['issues']}
        assert issue in codes
        if amount == 350000:
            assert 'BUDGET_EXCEEDED' in codes
        observed = state(persistence_engine, proposal)
        count = len(fixture.stub.requests)
        response = confirm(client, headers, proposal)
        assert response.status_code == 409 and response.json()['error']['code'] == 'PROPOSAL_BLOCKED'
        assert state(persistence_engine, proposal) == observed and len(fixture.stub.requests) == count


@pytest.mark.parametrize('cancel', [True, False], ids=['cancel', 'rollback'])
def test_modify_publication_is_atomic(persistence_engine, monkeypatch, cancel):
    with api(persistence_engine) as (client, origin, fixture, planning):
        headers = auth(client, origin)
        tid, trip_id, base = create_base(client, headers)
        indoor_model(fixture)
        entered, release = Event(), Event()

        if cancel:
            publish = planning.store.publish

            def delayed(*args, **kwargs):
                entered.set()
                assert release.wait(8)
                return publish(*args, **kwargs)

            monkeypatch.setattr(planning.store, 'publish', delayed)
        else:
            append = UserResources.append_event

            def rollback(repo, run_id, kind, data):
                if kind == 'run.completed':
                    raise RuntimeError('injected publish rollback')
                return append(repo, run_id, kind, data)

            monkeypatch.setattr(UserResources, 'append_event', rollback)

        run_id = submit(client, headers, tid, modify_body(trip_id))['run_id']
        try:
            if cancel:
                assert entered.wait(8)
                assert client.post(f'/api/runs/{run_id}/cancel', headers=headers).status_code == 202
        finally:
            release.set()
        done = poll(client, headers, run_id)
        assert done['status'] == ('CANCELLED' if cancel else 'FAILED')
        assert done['result'] is None
        assert client.get(f'/api/trips/{trip_id}', headers=headers).json() == base
        assert not rows(persistence_engine, TripRevision, run_id)
        assert not any(row.emission_key == 'proposal_ready' for row in rows(persistence_engine, Message, run_id))
        assert not any(row.kind == 'PROPOSAL' for row in rows(persistence_engine, Artifact, run_id))
        terminal = [row.type for row in rows(persistence_engine, RunEvent, run_id)
                    if row.type in {'run.completed', 'run.failed', 'run.cancelled', 'proposal.ready'}]
        assert terminal == (['run.cancelled'] if cancel else ['run.failed'])
        with transaction(persistence_engine) as session:
            assert not session.scalar(select(Proposal).where(Proposal.source_run_id == UUID(run_id)))


def test_confirmation_rollback_allows_same_key_retry(persistence_engine, monkeypatch):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip_id, _ = create_base(client, headers)
        indoor_model(fixture)
        proposal = create_proposal(client, headers, tid, trip_id)
        ready = state(persistence_engine, proposal)
        count = len(fixture.stub.requests)
        record = UserResources.record_artifact

        def rollback(repo, run_id, kind, ref_id, digest):
            if kind == 'TRIP_REVISION':
                raise RuntimeError('injected confirmation rollback')
            return record(repo, run_id, kind, ref_id, digest)

        key = str(uuid4())
        with monkeypatch.context() as patch:
            patch.setattr(UserResources, 'record_artifact', rollback)
            with pytest.raises(RuntimeError, match='injected confirmation rollback'):
                confirm(client, headers, proposal, key=key)
        assert state(persistence_engine, proposal) == ready
        assert confirm(client, headers, proposal, key=key).status_code == 200
        assert state(persistence_engine, proposal)['confirmed'] == 2
        assert len(fixture.stub.requests) == count


def test_competing_proposals_serialize_head_change(persistence_engine):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip_id, _ = create_base(client, headers)
        indoor_model(fixture)
        contenders = [create_proposal(client, headers, tid, trip_id) for _ in range(2)]
        barrier = Barrier(2)
        calls = len(fixture.stub.requests)

        def commit(proposal):
            barrier.wait(timeout=5)
            return confirm(client, headers, proposal)

        with ThreadPoolExecutor(max_workers=2) as executor:
            replies = list(executor.map(commit, contenders))
        assert sorted(reply.status_code for reply in replies) == [200, 409]
        pg = [state(persistence_engine, item) for item in contenders]
        assert sorted(row['proposal'] for row in pg) == ['CONFIRMED', 'READY']
        assert all(row['current'] == 2 and len(row['versions']) == 2 for row in pg)
        assert sorted(len(row['messages']) for row in pg) == [2, 3]
        assert len(fixture.stub.requests) == calls


def test_modify_rejects_replacement_outside_target_day(persistence_engine):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip_id, base = create_base(client, headers)
        stop = base['itinerary']['days'][0]['stops'][0]
        fixture.model_override['modify_day'] = lambda _: {'replacements': [
            {**{key: stop[key] for key in ('stop_id', 'kind', 'start_at', 'end_at')}, 'label': '测试景点G',
             'environment': 'INDOOR', 'costs': []}], 'questions': []}
        run_id = submit(client, headers, tid, modify_body(trip_id))['run_id']
        result = poll(client, headers, run_id)
        assert result['status'] == 'FAILED' and result['error']['error']['code'] == 'INVALID_MODEL_OUTPUT'
        assert not any(e.type == 'proposal.ready' for e in rows(persistence_engine, RunEvent, run_id))
        assert client.get(f'/api/trips/{trip_id}', headers=headers).json() == base


@pytest.mark.parametrize('detail_field,place_found', [(True, True), (False, True), (False, False)],
                         ids=['explicit-detail', 'detail-without-environment', 'place-miss'])
def test_replacement_environment_requires_matching_detail(persistence_engine, detail_field, place_found):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip_id, _ = create_base(client, headers)
        label = '测试景点G'
        if not detail_field:
            fixture.by_label[label].pop('environment')
        if not place_found:
            fixture.missing.add(label)
        indoor_model(fixture, label=label, estimate=None)
        proposal = create_proposal(client, headers, tid, trip_id)
        stop = proposal['itinerary']['days'][1]['stops'][0]
        assert (stop['place_ref'] is not None) is place_found
        assert stop['environment'] == ('INDOOR' if detail_field else 'UNKNOWN')
        assert stop['costs'][0]['amount_minor'] is None and stop['costs'][0]['status'] == 'UNKNOWN'
        if detail_field:
            assert len(stop['evidence_ids']) == 1
            evidence = next(row for row in rows(persistence_engine, Evidence, proposal['source_run_id'])
                            if str(row.evidence_id) in stop['evidence_ids'])
            assert evidence.normalized_json['operation'] == 'get_place_details'
            assert evidence.data_origin == 'FIXTURE'
            detail, = evidence.normalized_json['data']['items']
            assert detail['place_id'] == stop['place_ref']['place_id']
            assert detail['environment'] == 'INDOOR'
        else:
            assert 'place_environment: unknown' in proposal['verification_report']['unverified_items']
        confirmed = confirm(client, headers, proposal)
        assert confirmed.status_code == 200
        saved = client.get(f'/api/trips/{trip_id}/revisions/2', headers=headers).json()
        assert saved['itinerary']['days'][1]['stops'][0] == stop


@pytest.mark.parametrize('retain', [True, False], ids=['retain-last-estimate', 'remove-last-estimate'])
def test_taxi_estimate_note_follows_retained_route_evidence(persistence_engine, retain):
    with api(persistence_engine) as (client, origin, fixture, _):
        expected_note = '出租车时长来自高德驾车估算。每人车费未知。'
        taxi_day = 1 if retain else 2
        original = fixture.day

        def day_modes(day):
            value = original(day)
            if day == taxi_day:
                value['connections'][0]['mode'] = 'taxi'
            return value

        fixture.day = day_modes
        headers = auth(client, origin)
        tid, trip_id, initial = create_base(client, headers)
        assert expected_note in initial['verification_report']['unverified_items']
        old_leg = initial['itinerary']['days'][taxi_day - 1]['route_legs'][0]
        assert old_leg['duration_minutes'] is not None and old_leg['evidence_ids']

        if not retain:
            original_response = fixture.stub.handler

            def no_replacement_route(path, query, body):
                if path == '/v3/direction/driving' and query['origin'][0] == '120.210000,30.250000':
                    return 200, {'status': '1', 'route': {'paths': []}}, {}
                return original_response(path, query, body)

            fixture.stub.handler = no_replacement_route
        indoor_model(fixture)
        proposal = create_proposal(client, headers, tid, trip_id)
        assert (expected_note in proposal['verification_report']['unverified_items']) is retain
        plan_leg = proposal['itinerary']['days'][taxi_day - 1]['route_legs'][0]
        if retain:
            assert plan_leg == old_leg
        else:
            assert plan_leg['status'] == 'UNKNOWN' and not plan_leg['evidence_ids']
        assert confirm(client, headers, proposal).status_code == 200
        saved = client.get(f'/api/trips/{trip_id}/revisions/2', headers=headers).json()
        assert (expected_note in saved['verification_report']['unverified_items']) is retain


@pytest.mark.parametrize('changes_route', [False, True], ids=['start-only', 'departure-changed'])
def test_time_edit_keeps_activity_and_only_requeries_affected_route(persistence_engine, changes_route):
    with api(persistence_engine) as (client, origin, fixture, _):
        headers = auth(client, origin)
        tid, trip_id, initial = create_base(client, headers)
        base_day = initial['itinerary']['days'][1]
        base_stop, base_leg = base_day['stops'][0], base_day['route_legs'][0]
        key, value = ('end_at', '2026-11-03T11:05:00+08:00') if changes_route else (
            'start_at', '2026-11-03T09:50:00+08:00')

        def time_edit(data):
            stop = data['required']['stops'][0]
            assert stop['costs'][0]['amount_minor'] == base_stop['costs'][0]['amount_minor']
            fields = {name: stop[name] for name in ('stop_id', 'kind', 'label', 'start_at', 'end_at', 'environment')}
            return {'questions': [], 'replacements': [{**fields, key: value, 'costs': []}]}

        fixture.model_override['modify_day'] = time_edit
        start = len(fixture.stub.requests)
        body = {**modify_body(trip_id), 'text': '只把第二天首个活动的结束时间推迟五分钟。' if changes_route
                else '只把第二天首个活动的开始时间提前十分钟，其他内容保持原样。'}
        run = poll(client, headers, submit(client, headers, tid, body)['run_id'])
        assert run['status'] == 'SUCCEEDED'
        proposal = client.get(f"/api/proposals/{run['result']['proposal_id']}", headers=headers).json()
        updated = proposal['itinerary']['days'][1]
        assert updated['stops'][0] == {**base_stop, key: value}
        assert updated['stops'][1] == base_day['stops'][1]
        leg = updated['route_legs'][0]
        route_requests = [r for r in fixture.stub.requests[start:] if r['path'].startswith('/v3/direction/')]
        if changes_route:
            query, = route_requests
            assert query['query']['time'] == ['11:05']
            assert leg['evidence_ids'] != base_leg['evidence_ids']
            assert leg['costs'][0]['status'] == 'UNKNOWN'
            assert '缺失费用' in proposal['diff_json']['cost_note']
        else:
            assert not route_requests and leg == base_leg
            assert proposal['diff_json']['estimated_delta'] == {'direction': 'UNCHANGED', 'amount_minor': 0}
        assert confirm(client, headers, proposal).status_code == 200
        assert client.get(f'/api/trips/{trip_id}/revisions/2', headers=headers).json()['itinerary']['days'][1] == updated


@pytest.mark.parametrize('shift,amount,change_fee', [
    (False, 3000, True), (True, 3000, True), (False, 0, True), (False, None, True), (True, None, False),
], ids=['fee-only', 'fee-and-time', 'zero-estimate', 'explicit-unknown', 'no-fee-edit'])
def test_same_stop_fee_patch_preserves_other_costs_and_routes(persistence_engine, monkeypatch, shift, amount, change_fee):
    with api(persistence_engine) as (client, origin, fixture, planner):
        headers = auth(client, origin)
        original_day = fixture.day

        def with_other_cost(index):
            day = original_day(index)
            if index == 2:
                day['stops'][0]['costs'].append({'category': 'local_transport', 'amount_minor': 500})
            return day

        fixture.day = with_other_cost
        publish = planner.store.publish

        def attach_fixture_evidence(principal, run_id, plan, report, references, deadline):
            stop = plan.days[1].stops[0]
            evidence_id, = stop.evidence_ids
            for entry in stop.costs:
                entry.evidence_ids = [evidence_id]
            return publish(principal, run_id, plan, report, references, deadline)

        # Establish citeable fixture estimates through the original publish transaction.
        with monkeypatch.context() as patch:
            patch.setattr(planner.store, 'publish', attach_fixture_evidence)
            tid, trip_id, base = create_base(client, headers)
        day = base['itinerary']['days'][1]
        original = day['stops'][0]
        assert original['costs'][0]['amount_minor'] == 5000

        def edit(data):
            stop = data['required']['stops'][0]
            fields = {name: stop[name] for name in ('stop_id', 'kind', 'label', 'start_at', 'end_at', 'environment')}
            if shift:
                fields['start_at'] = '2026-11-03T09:50:00+08:00'
            updates = [{'category': 'attractions', 'amount_minor': amount}] if change_fee else []
            return {'questions': [], 'replacements': [{**fields, 'costs': updates}]}

        fixture.model_override['modify_day'] = edit
        request = modify_body(trip_id)
        adjustment = '时间提前十分钟。' if shift else '保持时间。'
        price = ('保持原费用。' if not change_fee else '门票价格改为未知。' if amount is None
                 else f'门票按每人{amount // 100}元估算。')
        request['text'] = '修改第2天第一站。' + adjustment + price + '保留其余费用。'
        accepted = submit(client, headers, tid, request)
        run = poll(client, headers, accepted['run_id'])
        assert run['status'] == 'SUCCEEDED'
        proposal = client.get(f"/api/proposals/{run['result']['proposal_id']}", headers=headers).json()
        expected_stop = {**original, 'costs': list(original['costs'])}
        if shift:
            expected_stop['start_at'] = '2026-11-03T09:50:00+08:00'
        if change_fee:
            expected_stop['costs'][0] = {**original['costs'][0], 'amount_minor': amount,
                'status': 'UNKNOWN' if amount is None else 'ESTIMATED', 'evidence_ids': []}

        after = proposal['itinerary']
        assert after['days'][1]['stops'][0] == expected_stop
        assert after['days'][1]['route_legs'] == day['route_legs']
        diff = proposal['diff_json']
        before_day, after_day = diff['days'][0]['before'], diff['days'][0]['after']
        assert before_day['stops'][0] == original and after_day['stops'][0] == expected_stop
        prior = base['itinerary']['cost_summary']
        decrease = 5000 - (amount if amount is not None else 0) if change_fee else 0
        assert diff['estimated_delta'] == {
            'direction': 'DECREASE' if decrease else 'UNCHANGED', 'amount_minor': decrease}
        summary = proposal['verification_report']['cost_summary']
        assert summary == after['cost_summary']
        assert summary['estimated_minor'] == prior['estimated_minor'] - decrease
        assert summary['known_minor'] == prior['known_minor'] == 0
        assert summary['unknown_item_count'] == prior['unknown_item_count'] + int(change_fee and amount is None)

        before_confirm = len(fixture.stub.requests)
        assert confirm(client, headers, proposal).status_code == 200
        assert len(fixture.stub.requests) == before_confirm
        history = client.get(f'/api/trips/{trip_id}/revisions/2', headers=headers).json()
        assert history['itinerary'] == after
        assert history['verification_report']['cost_summary'] == summary


@pytest.mark.parametrize('index,second_amount,error', [
    (0, 2000, None),
    (2, 5000, None),
    (None, 2000, 'CLARIFICATION_REQUIRED'),
    (1, 2000, 'INVALID_MODEL_OUTPUT'),
    (7, 2000, 'INVALID_MODEL_OUTPUT'),
], ids=['first-item', 'second-item-equal-amount', 'ambiguous-category', 'wrong-category', 'out-of-range'])
def test_cost_item_edit_uses_base_array_position(persistence_engine, monkeypatch, index, second_amount, error):
    with api(persistence_engine) as (client, origin, fixture, planner):
        headers = auth(client, origin)
        original_day = fixture.day

        def cost_layout(day_index):
            day = original_day(day_index)
            if day_index == 2:
                day['stops'][0]['costs'].extend([
                    {'category': 'local_transport', 'amount_minor': None},
                    {'category': 'attractions', 'amount_minor': second_amount},
                ])
            return day

        fixture.day = cost_layout
        publish = planner.store.publish

        def attach_fixture_evidence(principal, run_id, plan, report, references, deadline):
            first, second = plan.days[1].stops
            first.costs[0].evidence_ids = first.evidence_ids
            first.costs[1].evidence_ids = [*first.evidence_ids, *second.evidence_ids]
            first.costs[2].evidence_ids = second.evidence_ids
            return publish(principal, run_id, plan, report, references, deadline)

        with monkeypatch.context() as patch:
            patch.setattr(planner.store, 'publish', attach_fixture_evidence)
            tid, trip_id, baseline = create_base(client, headers)
        before_day = baseline['itinerary']['days'][1]
        before = before_day['stops'][0]
        assert [entry['amount_minor'] for entry in before['costs']] == [5000, None, second_amount]

        def edit(data):
            stop = data['required']['stops'][0]
            assert [entry['cost_index'] for entry in stop['costs']] == [0, 1, 2]
            fields = {key: stop[key] for key in ('stop_id', 'label', 'kind', 'environment', 'start_at', 'end_at')}
            quote = {'category': 'attractions', 'amount_minor': 3000}
            if index is not None:
                quote['cost_index'] = index
            return {'questions': [], 'replacements': [{**fields, 'costs': [quote]}]}

        fixture.model_override['modify_day'] = edit
        source = '第二笔' if index == 2 else '第一笔' if index == 0 else '景点'
        body = {**modify_body(trip_id), 'text': f'第二天第一站，仅将{source}费用改为每人30元估算。'}
        run_id = submit(client, headers, tid, body)['run_id']
        done = poll(client, headers, run_id)
        assert client.get(f'/api/trips/{trip_id}', headers=headers).json() == baseline
        if error:
            assert done['status'] == 'FAILED' and done['error']['error']['code'] == error
            assert not any(event.type == 'proposal.ready' for event in rows(persistence_engine, RunEvent, run_id))
            assert not rows(persistence_engine, TripRevision, run_id)
            if error == 'CLARIFICATION_REQUIRED':
                assert any(row.emission_key == 'clarification' for row in rows(persistence_engine, Message, run_id))
            return

        assert done['status'] == 'SUCCEEDED'
        proposal = client.get(f"/api/proposals/{done['result']['proposal_id']}", headers=headers).json()
        changed = list(before['costs'])
        changed[index] = {**changed[index], 'amount_minor': 3000, 'status': 'ESTIMATED', 'evidence_ids': []}
        after_day = {**before_day, 'stops': [{**before, 'costs': changed}, before_day['stops'][1]]}
        assert proposal['itinerary']['days'][1] == after_day
        diff = proposal['diff_json']
        assert diff['days'] == [{'day_index': 2, 'before': before_day, 'after': after_day}]
        assert diff['estimated_delta'] == {'direction': 'DECREASE', 'amount_minor': 2000}
        prior = baseline['itinerary']['cost_summary']
        assert proposal['verification_report']['cost_summary'] == {**prior, 'estimated_minor': prior['estimated_minor'] - 2000}
        requests = len(fixture.stub.requests)
        assert confirm(client, headers, proposal).status_code == 200
        assert len(fixture.stub.requests) == requests
        assert client.get(f'/api/trips/{trip_id}/revisions/1', headers=headers).json() == baseline
        history = client.get(f'/api/trips/{trip_id}/revisions/2', headers=headers).json()
        assert history['itinerary'] == proposal['itinerary']
        assert history['verification_report'] == proposal['verification_report']
