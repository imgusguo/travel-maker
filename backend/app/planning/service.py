"""One lifespan-owned in-process worker. PostgreSQL fences process ownership."""
import asyncio
import logging
from uuid import UUID

from redis.exceptions import RedisError

from app.auth.service import AuthError
from app.execution.contracts import ExecutionRejected
from app.execution.executor import ToolExecutor
from app.persistence.database import PersistenceError
from app.planning.pipeline import Pipeline
from app.planning.store import PlanningFailure, RunStore
from app.providers.config import ProviderConfigurationError, ProviderSettings
from app.providers.security import addresses

logger = logging.getLogger(__name__)


class PlanningService:
    def __init__(self, auth, *, adapters=None, resolver=addresses, policy=None, reference_clock=None):
        self.auth = auth
        self.store = RunStore(auth, reference_clock)
        self.adapters = adapters
        self.resolver = resolver
        self.policy = policy
        self.jobs = {}
        self.ready = asyncio.Event()
        self.submissions = set()
        self.worker = None
        self.executor = None

    async def start(self):
        if not await asyncio.to_thread(self.store.start):
            logger.warning('Planning execution owner unavailable')
            return
        adapters = self.adapters
        if adapters is None:
            adapters = {}
            if self.auth.settings.data_mode == 'REAL':
                try:
                    adapters = ProviderSettings.local().adapters()
                except (ProviderConfigurationError, ValueError):
                    logger.warning('Planning provider configuration unavailable')
        self.executor = ToolExecutor(self.auth, adapters, resolver=self.resolver, policy=self.policy, boundary=self.boundary)
        self.worker = asyncio.create_task(self.work())

    def boundary(self, session, row):
        self.store.owns_execution(session)
        if row.execution_owner_id != self.store.owner:
            raise ExecutionRejected('CANCELLED')

    async def submit(self, principal, thread_id, key, body):
        async def commit_and_enqueue():
            accepted, replay = await asyncio.to_thread(self.store.submit, principal, thread_id, key, body)
            if not replay:
                self.jobs[UUID(accepted['run_id'])] = principal
                self.ready.set()
            return accepted

        task = asyncio.create_task(commit_and_enqueue())
        self.submissions.add(task)

        def discard(finished):
            self.submissions.discard(finished)
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(discard)
        return await asyncio.shield(task)

    async def cancel(self, principal, run_id):
        status, http = await asyncio.to_thread(self.store.cancel, principal, run_id)
        if status == 'CANCELLED':
            self.jobs.pop(run_id, None)
        return status, http

    async def work(self):
        while True:
            await self.ready.wait()
            while self.jobs:
                run_id = next(iter(self.jobs))
                principal = self.jobs.pop(run_id)
                await self.execute(principal, run_id)
            self.ready.clear()

    async def execute(self, principal, run_id):
        try:
            await Pipeline(self.store, self.executor, principal, run_id, self.auth.settings).run()
            return
        except PlanningFailure as exc:
            code, questions = exc.code, exc.questions
        except (ExecutionRejected, AuthError, PersistenceError, RedisError) as exc:
            logger.info('Planning boundary stopped run %s (%s)', run_id, getattr(exc, 'code', type(exc).__name__))
            code = {'BUDGET_EXHAUSTED': 'BUDGET_EXHAUSTED', 'DEADLINE_EXCEEDED': 'UPSTREAM_TIMEOUT',
                    'AUTH_REQUIRED': 'AUTH_REQUIRED', 'REVISION_CONFLICT': 'REVISION_CONFLICT', 'DEPENDENCY_UNAVAILABLE': 'DEPENDENCY_UNAVAILABLE',
                    'CANCELLED': 'EXECUTION_INTERRUPTED', 'FORBIDDEN': 'AUTH_REQUIRED'}.get(
                        getattr(exc, 'code', 'DEPENDENCY_UNAVAILABLE'), 'UPSTREAM_ERROR')
            questions = ()
        except Exception as exc:
            logger.error('Unexpected planning failure for run %s (%s)', run_id, type(exc).__name__)
            code, questions = 'UPSTREAM_ERROR', ()
        try:
            await asyncio.to_thread(self.store.fail, run_id, principal.user_id, code, questions)
        except (PersistenceError, AuthError):
            logger.error('Could not settle planning run %s', run_id)

    async def close(self):
        await asyncio.gather(*self.submissions, return_exceptions=True)
        try:
            if self.worker:
                self.worker.cancel()
                await asyncio.gather(self.worker, return_exceptions=True)
            if self.executor:
                await self.executor.close()
        finally:
            await asyncio.to_thread(self.store.stop)
