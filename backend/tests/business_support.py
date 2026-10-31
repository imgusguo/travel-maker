"""FIXTURE-only history seeding for users obtained through real HTTP auth.

This is privileged test setup, never a production run/message write endpoint.
No fixture user or successful authentication is synthesized here.
"""
import copy
import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

from app.config import ROOT
from app.persistence.models import Message, TripRevision
from app.persistence.repositories import UserResources
from tests.persistence_support import submission, end_fixture_run
from sqlalchemy import select


def _evidence_ids(value):
    result = set()
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ('evidence_ids', 'recommendation_evidence_ids'):
                result.update(child)
            else:
                result.update(_evidence_ids(child))
    elif isinstance(value, list):
        for child in value:
            result.update(_evidence_ids(child))
    return result


def seed_history(session, actor, thread_id=None, revisions=3):
    """Copy fixed samples, remap owned references, publish via existing repos."""
    samples = {item['id']: item['value'] for item in json.loads(
        (ROOT/'contracts/fixtures/p0-cases.json').read_text(encoding='utf-8'))['examples'] if item['valid']}
    repo = UserResources(session, actor.scope)
    thread_id = thread_id or repo.create_thread('[FIXTURE] history thread').thread_id
    run = submission(session, actor, thread_id, content='[FIXTURE] initial request')
    mapping = {}
    for old in sorted(_evidence_ids(samples['itinerary']) | _evidence_ids(samples['verification_report'])):
        evidence = repo.record_evidence(run.run_id, 'WEB', 'fixture', datetime.now(timezone.utc), None,
            'FIXTURE', {'notice': '[FIXTURE] stored reference, no external service called'})
        mapping[old] = str(evidence.evidence_id)
    text = json.dumps({'itinerary': samples['itinerary'], 'report': samples['verification_report']})
    for old, new in mapping.items():
        text = text.replace(old, new)
    copied = json.loads(text)
    itinerary, report = copied['itinerary'], copied['report']
    itinerary['title'] = '[FIXTURE] immutable version 1'
    first, _ = repo.create_trip_revision(thread_id, run.run_id, '[FIXTURE] history trip',
        itinerary, report, [UUID(value) for value in mapping.values()])
    trip_id, first_run = first.trip_id, run.run_id
    first_assistant = None
    for index in range(3):
        row, _ = repo.append_assistant_message(run.run_id, 'fixture_answer_'+str(index),
            '[FIXTURE] answer '+str(index), [
                {'kind': 'TRIP_REVISION', 'id': str(trip_id), 'revision': 1},
                *([{'kind': 'EVIDENCE', 'id': next(iter(mapping.values())), 'revision': None}] if mapping else []),
            ])
        first_assistant = first_assistant or row.message_id
    end_fixture_run(session, run)
    for number in range(2, revisions+1):
        modify = submission(session, actor, thread_id, kind='MODIFY', target_trip_id=trip_id,
            base_revision=number-1, content='[FIXTURE] request version '+str(number))
        updated = copy.deepcopy(itinerary)
        updated['title'] = '[FIXTURE] immutable version '+str(number)
        next_report = copy.deepcopy(report)
        next_report['report_id'] = str(uuid4())
        repo.append_trip_revision(trip_id, number-1, modify.run_id, 'fixture_commit_'+str(number),
            updated, next_report, [UUID(value) for value in mapping.values()])
        repo.append_assistant_message(modify.run_id, 'fixture_answer', '[FIXTURE] version '+str(number),
            [{'kind': 'TRIP_REVISION', 'id': str(trip_id), 'revision': number}])
        end_fixture_run(session, modify)
    messages = list(session.scalars(select(Message).where(Message.thread_id == thread_id).order_by(Message.sequence)))
    versions = list(session.scalars(select(TripRevision).where(TripRevision.trip_id == trip_id)
        .order_by(TripRevision.created_at.desc(), TripRevision.revision_id.desc())))
    return dict(thread=thread_id, trip=trip_id, run=first_run, assistant=first_assistant,
        input=run.input_message_id, evidence=[UUID(value) for value in mapping.values()],
        message_ids=[row.message_id for row in messages], sequences=[row.sequence for row in messages],
        revision_order=[row.revision for row in versions], revision_ids=[row.revision_id for row in versions])
