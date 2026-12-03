from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import load_settings
from app.health import ApiError, DependencyStatus, ErrorBody, ErrorDetail, LiveHealth, ReadyHealth
from app.resources import Resources
from app.auth.routes import router as auth_router
from app.auth.service import AuthService, AuthError
from app.auth.security import PasswordUnavailable
from app.persistence.database import PersistenceError
from app.business.cursors import Cursors
from app.business.routes import router as business_router
from app.planning.routes import router as planning_router
from app.planning.service import PlanningService


def create_app(settings=None, *, planning_options=None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        resources = Resources(settings)
        app.state.resources = resources
        app.state.auth = AuthService(settings)
        planning = PlanningService(app.state.auth, **(planning_options or {}))
        app.state.planning = planning
        try:
            await planning.start()
            yield
        finally:
            try:
                await planning.close()
            finally:
                try:
                    await resources.close()
                finally:
                    await run_in_threadpool(app.state.auth.close)

    app = FastAPI(title="Travel Maker", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.cursors = Cursors(settings.cursor_signing_key)
    app.add_middleware(
        CORSMiddleware, allow_origins=settings.browser_origins,
        allow_credentials=True, allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Content-Type", "X-CSRF-Token", "X-Travel-Client", "Idempotency-Key"],
        expose_headers=["Retry-After"],
    )

    @app.middleware('http')
    async def no_auth_cache(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(('/api/auth/', '/api/me', '/api/threads', '/api/trips', '/api/runs', '/api/proposals')):
            response.headers['Cache-Control'] = 'no-store'
            response.headers['Pragma'] = 'no-cache'
        return response

    def error_response(code, status, retry_after=None):
        messages = {'INVALID_CREDENTIALS': 'Invalid username or password',
                    'AUTH_REQUIRED': 'Authentication required', 'USERNAME_TAKEN': 'Username unavailable',
                    'FORBIDDEN': 'Request policy rejected', 'INVALID_REQUEST': 'Invalid request',
                    'RATE_LIMITED': 'Request rate limit exceeded',
                    'DEPENDENCY_UNAVAILABLE': 'Required dependencies are unavailable'}
        body = ApiError(error=ErrorBody(code=code, message=messages.get(code, 'Request rejected'),
            retryable=status in (429, 503), details=[]), request_id=uuid4())
        headers = {'Cache-Control': 'no-store'}
        if retry_after is not None:
            headers['Retry-After'] = str(retry_after)
        return JSONResponse(status_code=status, content=body.model_dump(mode='json'), headers=headers)

    @app.exception_handler(AuthError)
    async def auth_failure(request, exc):
        return error_response(exc.code, exc.status, exc.retry_after)

    @app.exception_handler(PersistenceError)
    async def persistence_failure(request, exc):
        return error_response(exc.code, exc.http_status, 2 if exc.http_status == 503 else None)

    @app.exception_handler(RedisError)
    @app.exception_handler(PasswordUnavailable)
    async def redis_failure(request, exc):
        return error_response('DEPENDENCY_UNAVAILABLE', 503, 2)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, exc):
        # Pydantic's raw errors contain rejected inputs, including passwords.
        return error_response('INVALID_REQUEST', 422)

    @app.exception_handler(StarletteHTTPException)
    async def protocol_error(request, exc):
        status = 422 if exc.status_code == 400 else exc.status_code
        code = {401: 'AUTH_REQUIRED', 403: 'FORBIDDEN', 404: 'NOT_FOUND'}.get(status, 'INVALID_REQUEST')
        return error_response(code, status)

    app.include_router(auth_router)
    app.include_router(business_router)
    app.include_router(planning_router)

    @app.get("/api/health/live", response_model=LiveHealth)
    async def live() -> LiveHealth:
        return LiveHealth(app_env=settings.app_env, data_mode=settings.data_mode)

    @app.get("/api/health/ready", response_model=ReadyHealth,
             responses={503: {"model": ApiError}})
    async def ready(request: Request):
        checks = await request.app.state.resources.readiness()
        if all(status == "ok" for status in checks.values()):
            return ReadyHealth(dependencies=DependencyStatus())
        error = ApiError(
            error=ErrorBody(
                code="DEPENDENCY_UNAVAILABLE", message="Required dependencies are unavailable",
                retryable=True,
                details=[ErrorDetail(path=name, reason=status,
                                     hint="Check the isolated project service and configuration")
                         for name, status in checks.items()],
            ), request_id=uuid4(),
        )
        return JSONResponse(status_code=503, content=error.model_dump(mode="json"),
                            headers={"Retry-After": "2", "Cache-Control": "no-store"})

    return app
