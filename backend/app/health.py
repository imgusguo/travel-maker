from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorDetail(StrictModel):
    path: str = Field(max_length=200)
    reason: str = Field(min_length=1, max_length=100)
    hint: str = Field(max_length=300)


class ErrorBody(StrictModel):
    code: Literal["DEPENDENCY_UNAVAILABLE"]
    message: str = Field(min_length=1, max_length=300)
    retryable: bool
    details: list[ErrorDetail] = Field(max_length=30)


class ApiError(StrictModel):
    # Only the error code currently used by P0-01; no placeholder business models.
    error: ErrorBody
    request_id: UUID


class LiveHealth(StrictModel):
    status: Literal["alive"] = "alive"
    app_env: Literal["development", "test", "production"]
    data_mode: Literal["FIXTURE", "REAL"]


class DependencyStatus(StrictModel):
    postgresql: Literal["ok"] = "ok"
    redis: Literal["ok"] = "ok"


class ReadyHealth(StrictModel):
    status: Literal["ready"] = "ready"
    dependencies: DependencyStatus
