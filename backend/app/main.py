from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import load_settings
from app.health import ApiError, DependencyStatus, ErrorBody, ErrorDetail, LiveHealth, ReadyHealth
from app.resources import Resources


def create_app() -> FastAPI:
    settings = load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        resources = Resources(settings)
        app.state.resources = resources
        try:
            yield
        finally:
            await resources.close()

    app = FastAPI(title="Travel Maker", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware, allow_origins=[settings.frontend_origin],
        allow_credentials=True, allow_methods=["GET"], allow_headers=[],
    )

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
