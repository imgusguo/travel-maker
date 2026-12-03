"""Proposal projection and confirmation inside the caller's authorized transaction."""
from datetime import timezone
from uuid import UUID

from pydantic import ValidationError

from app.business.routes import evidence_references
from app.domain.contracts import Itinerary, VerificationReport
from app.execution.ledger import sha, utcnow
from app.persistence.database import PersistenceError, conflict, not_found
from app.planning.contracts import ProposalView


def public_json(snapshot):
    return {key: value for key, value in snapshot.items() if key != 'schema_version'}


def proposal_hash(trip_id, base_revision, itinerary, report, impact_days, expires_at):
    return sha({'schema_version': 'p0.v1', 'trip_id': str(trip_id), 'base_revision': base_revision,
        'itinerary': itinerary, 'verification_report': report, 'impact_days': impact_days,
        'expires_at': expires_at.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')})


def result_for(row):
    return {'kind': 'PROPOSAL', 'trip_id': str(row.trip_id), 'revision': None, 'proposal_id': str(row.proposal_id)}


def reference_for(row):
    return {'kind': 'PROPOSAL', 'id': str(row.proposal_id), 'revision': None}


def evidence_ids(repo, itinerary, report):
    ids = sorted({UUID(str(key)) for _, key, _ in evidence_references([itinerary, report])}, key=str)
    repo.require_reference_owners([('EVIDENCE', key, None) for key in ids])
    return ids


def view(repo, proposal_id):
    row = repo.get_proposal(proposal_id)
    report = public_json(row.report_json)
    evidence_ids(repo, row.itinerary_json, report)
    status = 'EXPIRED' if row.status == 'READY' and row.expires_at <= utcnow() else row.status
    try:
        return ProposalView(proposal_id=row.proposal_id, trip_id=row.trip_id, base_revision=row.base_revision,
            source_run_id=row.source_run_id, status=status, content_hash=row.content_hash, impact_days=row.impact_days,
            itinerary=row.itinerary_json, verification_report=report, expires_at=row.expires_at,
            confirmed_revision=row.confirmed_revision, diff_json=public_json(row.diff_json))
    except ValidationError:
        raise PersistenceError('DEPENDENCY_UNAVAILABLE', 503, 'Stored proposal unavailable') from None


def confirm(repo, proposal_id, key, request):
    found = repo.get_proposal(proposal_id)
    operation = f'/api/proposals/{proposal_id}/confirm'
    request_hash = sha(request.model_dump(mode='json'))
    replay = repo._lock_idempotency(operation, key, request_hash)
    run = repo.lock_thread_run(found.source_run_id)
    trip = repo.get_trip(found.trip_id, lock=True)
    row = repo.get_proposal(proposal_id, lock=True)
    if run.status != 'SUCCEEDED' or not run.result_ref or run.result_ref.get('proposal_id') != str(proposal_id):
        raise not_found()
    report = public_json(row.report_json)
    expected_hash = proposal_hash(row.trip_id, row.base_revision, row.itinerary_json,
                                   report, row.impact_days, row.expires_at)
    if row.base_revision != request.expected_revision or row.content_hash != request.content_hash or (
            row.content_hash != expected_hash):
        raise conflict('REVISION_CONFLICT')

    if row.status == 'CONFIRMED':
        version = repo.get_trip_revision(row.trip_id, row.confirmed_revision)
        if version.source_run_id != row.source_run_id or version.submission_key != f'confirm:{proposal_id}':
            raise conflict('REVISION_CONFLICT')
    else:
        if row.status == 'EXPIRED' or row.expires_at <= utcnow():
            raise conflict('PROPOSAL_EXPIRED')
        if row.status != 'READY':
            raise conflict('PROPOSAL_BLOCKED')
        if trip.current_revision != row.base_revision:
            raise conflict('REVISION_CONFLICT')
        try:
            Itinerary.model_validate(row.itinerary_json)
            quality = VerificationReport.model_validate(report)
        except ValidationError:
            raise conflict('PROPOSAL_BLOCKED') from None
        if quality.structure_status == 'FAIL' or quality.fact_status == 'CONFLICT':
            raise conflict('PROPOSAL_BLOCKED')
        version, _ = repo.append_trip_revision(row.trip_id, row.base_revision, row.source_run_id,
            f'confirm:{proposal_id}', row.itinerary_json, report, evidence_ids(repo, row.itinerary_json, report))
        row.status, row.confirmed_revision = 'CONFIRMED', version.revision
        repo.append_assistant_message(row.source_run_id, f'confirm:{proposal_id}',
            f'已确认修改并保存第 {version.revision} 版行程。', [
                {'kind': 'TRIP_REVISION', 'id': str(row.trip_id), 'revision': version.revision}])
        repo.record_artifact(row.source_run_id, 'TRIP_REVISION', version.revision_id, sha(row.itinerary_json))
        repo.record_artifact(row.source_run_id, 'VERIFICATION_REPORT', version.revision_id, sha(report))

    result = {'trip_id': str(row.trip_id), 'revision': version.revision, 'proposal_id': str(proposal_id)}
    if replay is None:
        repo._remember(operation, key, request_hash, proposal_id, 'PROPOSAL', result, status=200)
    return result


def diff_preview(before, after, prior_report, report, days):
    delta = after['cost_summary']['estimated_minor'] - before['cost_summary']['estimated_minor']
    direction = 'INCREASE' if delta > 0 else 'DECREASE' if delta < 0 else 'UNCHANGED'
    return {
        'days': [{'day_index': index, 'before': before['days'][index - 1], 'after': after['days'][index - 1]}
                 for index in days],
        'cost_summary': {'before': before['cost_summary'], 'after': after['cost_summary']},
        'estimated_delta': {'direction': direction, 'amount_minor': abs(delta)},
        'cost_note': ('含缺失费用，估算小计差异不能反映实际价格变化。'
                      if after['cost_summary']['unknown_item_count'] else '金额差异按估算小计列示。'),
        'quality': {'before': {k: prior_report[k] for k in ('structure_status', 'fact_status')},
                    'after': {k: report[k] for k in ('structure_status', 'fact_status')}},
        'unverified_items': {'before': prior_report['unverified_items'], 'after': report['unverified_items']},
        'issue_codes': sorted({item['rule_code'] for item in report['issues']}),
    }
