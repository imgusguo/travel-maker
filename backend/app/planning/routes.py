from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from app.auth.routes import CurrentUser
from app.business.routes import COMMON_ERRORS, IdempotencyKey, invalid, no_query, unambiguous_request
from app.health import ApiError
from app.planning.contracts import Accepted, CancelView, ConfirmRequest, Confirmed, ProposalView, RunRequest, RunView

router = APIRouter(dependencies=[Depends(unambiguous_request), Depends(no_query)],
                   responses={**COMMON_ERRORS, 404: {'model': ApiError}, 409: {'model': ApiError}})


@router.post('/api/threads/{thread_id}/runs', status_code=202, response_model=Accepted)
async def submit(thread_id: UUID, body: RunRequest, key: IdempotencyKey, request: Request, principal: CurrentUser):
    if len(request.headers.getlist('idempotency-key')) != 1:
        raise invalid()
    return await request.app.state.planning.submit(principal, thread_id, key, body)


@router.get('/api/runs/{run_id}', response_model=RunView)
def view(run_id: UUID, request: Request, principal: CurrentUser):
    return request.app.state.planning.store.view(principal, run_id)


@router.post('/api/runs/{run_id}/cancel', status_code=202, response_model=CancelView,
             responses={200: {'model': CancelView}})
async def cancel(run_id: UUID, request: Request, response: Response, principal: CurrentUser):
    if await request.body():
        raise invalid()
    status, response.status_code = await request.app.state.planning.cancel(principal, run_id)
    return CancelView(run_id=run_id, status=status)


@router.get('/api/proposals/{proposal_id}', response_model=ProposalView)
def proposal(proposal_id: UUID, request: Request, principal: CurrentUser):
    return request.app.state.planning.store.proposal(principal, proposal_id)


@router.post('/api/proposals/{proposal_id}/confirm', response_model=Confirmed)
def confirm(proposal_id: UUID, body: ConfirmRequest, key: IdempotencyKey, request: Request, principal: CurrentUser):
    if len(request.headers.getlist('idempotency-key')) != 1:
        raise invalid()
    return request.app.state.planning.store.proposal(principal, proposal_id, key, body)
