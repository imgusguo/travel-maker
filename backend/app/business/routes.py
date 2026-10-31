from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from pydantic import BeforeValidator, ValidationError

from app.auth.routes import CurrentUser
from app.business.models import (
    CreateThreadRequest, DeleteQuery, Itinerary, Memories, MemoryKey, MessagePage,
    MessageQuery, MessageView, PageQuery, Preference, PreferenceVersion, PreferenceWrite,
    Quality, RevisionPage, RevisionView, ThreadCreated, ThreadPage, ThreadView,
    TripPage, TripRevisionView, TripView, VerificationReport, check_preference, decimal_integer,
)
from app.health import ApiError
from app.persistence.database import PersistenceError
from app.persistence.repositories import UserResources


def invalid():
    return PersistenceError('INVALID_REQUEST', 422, 'Invalid business request')


async def unambiguous_request(request: Request):
    if any(len(request.query_params.getlist(key)) != 1 for key in request.query_params):
        raise invalid()
    if request.method in ('GET', 'DELETE') and await request.body():
        raise invalid()


def no_query(request: Request):
    if request.query_params:
        raise invalid()


def canonical_uuid(value):
    if isinstance(value, UUID):
        return value
    if type(value) is str and str(UUID(value)) == value.lower():
        return value
    raise ValueError('Expected a canonical UUID')


IdempotencyKey = Annotated[UUID, BeforeValidator(canonical_uuid), Header(alias='Idempotency-Key')]
RevisionNumber = Annotated[int, BeforeValidator(decimal_integer), Path(ge=1)]
COMMON_ERRORS = {status: {'model': ApiError} for status in (401, 403, 422, 429, 503)}
router = APIRouter(dependencies=[Depends(unambiguous_request)], responses=COMMON_ERRORS)


@contextmanager
def authorized_resources(request, principal):
    with request.app.state.auth.authorized_transaction(principal) as (session, _, _, _, _):
        try:
            yield UserResources(session, principal.scope)
        except ValidationError:
            # Stored snapshots are validated, never returned as arbitrary JSONB.
            raise PersistenceError('DEPENDENCY_UNAVAILABLE', 503, 'Stored response unavailable') from None


def preference_view(row):
    return Preference(key=row.key, value=row.value, version=row.version, scope=row.scope,
                      confirmed=row.confirmed, source=row.source, updated_at=row.updated_at)


def saved_quality(row):
    return Quality(structure_status=row['structure_status'], fact_status=row['fact_status'])


def evidence_references(value):
    references = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ('evidence_ids', 'recommendation_evidence_ids'):
                references.extend(('EVIDENCE', entry, None) for entry in child)
            else:
                references.extend(evidence_references(child))
    elif isinstance(value, list):
        for child in value:
            references.extend(evidence_references(child))
    return references


def revision_view(repo, row):
    report = {key: value for key, value in row.report_json.items() if key != 'schema_version'}
    result = TripRevisionView(trip_id=row.trip_id, revision=row.revision, source_run_id=row.source_run_id,
        submission_key=row.submission_key, itinerary=Itinerary.model_validate(row.itinerary_json),
        verification_report=VerificationReport.model_validate(report), created_at=row.created_at)
    repo.require_reference_owners(evidence_references(result.model_dump()))
    return result


@router.get('/api/me/memories', response_model=Memories, dependencies=[Depends(no_query)])
def memories(request: Request, principal: CurrentUser):
    with authorized_resources(request, principal) as repo:
        result = repo.read_preferences()
        return Memories(items=[preference_view(row) for row in result['items']],
            versions=[PreferenceVersion(**row) for row in result['versions']])


@router.put('/api/me/memories/{key}', response_model=Preference,
            responses={409: {'model': ApiError}}, dependencies=[Depends(no_query)])
def put_memory(key: MemoryKey, body: PreferenceWrite, request: Request, principal: CurrentUser):
    try:
        check_preference(key, body.value)
    except ValueError:
        raise invalid() from None
    with authorized_resources(request, principal) as repo:
        return preference_view(repo.put_preference(key, body.value, body.expected_version))


@router.delete('/api/me/memories/{key}', status_code=204,
               responses={404: {'model': ApiError}, 409: {'model': ApiError}})
def delete_memory(key: MemoryKey, query: Annotated[DeleteQuery, Query()], request: Request, principal: CurrentUser):
    with authorized_resources(request, principal) as repo:
        repo.delete_preference(key, query.expected_version)
    return Response(status_code=204)


@router.post('/api/threads', response_model=ThreadCreated, status_code=201,
             responses={409: {'model': ApiError}}, dependencies=[Depends(no_query)])
def create_thread(body: CreateThreadRequest, request: Request, principal: CurrentUser, idempotency_key: IdempotencyKey):
    if len(request.headers.getlist('idempotency-key')) != 1:
        raise invalid()
    with authorized_resources(request, principal) as repo:
        result, _ = repo.create_thread_idempotent(body.title, idempotency_key)
        return ThreadCreated.model_validate(result)


@router.get('/api/threads', response_model=ThreadPage)
def threads(query: Annotated[PageQuery, Query()], request: Request, principal: CurrentUser):
    cursors = request.app.state.cursors
    position = cursors.decode(query.cursor, principal.user_id, 'threads')
    with authorized_resources(request, principal) as repo:
        page = repo.list_threads(query.limit, position)
        return ThreadPage(items=[ThreadView(thread_id=row.thread_id, title=row.title,
            created_at=row.created_at, updated_at=row.updated_at) for row in page.items],
            next_cursor=cursors.encode(principal.user_id, 'threads', page.next_cursor))


@router.get('/api/threads/{thread_id}/messages', response_model=MessagePage, responses={404: {'model': ApiError}})
def messages(thread_id: UUID, query: Annotated[MessageQuery, Query()], request: Request, principal: CurrentUser):
    with authorized_resources(request, principal) as repo:
        page = repo.list_messages(thread_id, query.after_sequence, query.limit)
        items = [MessageView(message_id=row.message_id, thread_id=row.thread_id, sequence=row.sequence,
            role=row.role, content=row.content, status=row.status, run_id=row.run_id,
            references=row.references_json, created_at=row.created_at, updated_at=row.updated_at) for row in page.items]
        repo.require_reference_owners([(ref.kind, ref.id, ref.revision) for row in items for ref in row.references])
        return MessagePage(items=items, next_cursor=page.next_cursor)


@router.get('/api/trips', response_model=TripPage)
def trips(query: Annotated[PageQuery, Query()], request: Request, principal: CurrentUser):
    cursors = request.app.state.cursors
    position = cursors.decode(query.cursor, principal.user_id, 'trips')
    with authorized_resources(request, principal) as repo:
        page = repo.list_trip_summaries(query.limit, position)
        return TripPage(items=[TripView(trip_id=row['trip_id'], title=row['title'], current_revision=row['current_revision'],
            updated_at=row['updated_at'], quality=saved_quality(row), data_origin=row['data_origin']) for row in page.items],
            next_cursor=cursors.encode(principal.user_id, 'trips', page.next_cursor))


@router.get('/api/trips/{trip_id}', response_model=TripRevisionView,
            responses={404: {'model': ApiError}}, dependencies=[Depends(no_query)])
def trip(trip_id: UUID, request: Request, principal: CurrentUser):
    with authorized_resources(request, principal) as repo:
        return revision_view(repo, repo.current_trip_revision(trip_id))


@router.get('/api/trips/{trip_id}/revisions', response_model=RevisionPage, responses={404: {'model': ApiError}})
def revisions(trip_id: UUID, query: Annotated[PageQuery, Query()], request: Request, principal: CurrentUser):
    cursors = request.app.state.cursors
    with authorized_resources(request, principal) as repo:
        repo.get_trip(trip_id)  # Foreign/missing trip stays 404, independent of cursor contents.
        position = cursors.decode(query.cursor, principal.user_id, 'revisions', trip_id)
        page = repo.list_revision_summaries(trip_id, query.limit, position)
        return RevisionPage(items=[RevisionView(revision=row['revision'], source_run_id=row['source_run_id'],
            created_at=row['created_at'], quality=saved_quality(row), data_origin=row['data_origin']) for row in page.items],
            next_cursor=cursors.encode(principal.user_id, 'revisions', page.next_cursor, trip_id))


@router.get('/api/trips/{trip_id}/revisions/{revision}', response_model=TripRevisionView,
            responses={404: {'model': ApiError}}, dependencies=[Depends(no_query)])
def revision(trip_id: UUID, revision: RevisionNumber, request: Request, principal: CurrentUser):
    with authorized_resources(request, principal) as repo:
        return revision_view(repo, repo.get_trip_revision(trip_id, revision))
