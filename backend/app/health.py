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
    code: Literal["DEPENDENCY_UNAVAILABLE", "INVALID_REQUEST", "AUTH_REQUIRED",
                  "INVALID_CREDENTIALS", "USERNAME_TAKEN", "FORBIDDEN", "RATE_LIMITED",
                  "NOT_FOUND", "PREFERENCE_CONFLICT", "IDEMPOTENCY_CONFLICT",
                  "REVISION_CONFLICT", "PROPOSAL_EXPIRED", "PROPOSAL_BLOCKED",
                  "RUN_CONFLICT", "CANCEL_TOO_LATE", "CANCELLED", "CLARIFICATION_REQUIRED",
                  "UPSTREAM_TIMEOUT", "UPSTREAM_ERROR", "BUDGET_EXHAUSTED",
                  "INVALID_MODEL_OUTPUT", "EXECUTION_INTERRUPTED"]
    message: str = Field(min_length=1, max_length=300)
    retryable: bool
    details: list[ErrorDetail] = Field(max_length=30)


class ApiError(StrictModel):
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
