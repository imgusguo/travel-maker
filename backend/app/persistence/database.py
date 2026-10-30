from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError, StatementError
from sqlalchemy.orm import Session

from app.config import Settings


class PersistenceError(RuntimeError):
    def __init__(self, code, http_status, message, constraint=None):
        super().__init__(message)
        self.code, self.http_status, self.constraint = code, http_status, constraint


def not_found():
    return PersistenceError("NOT_FOUND", 404, "Resource not found")


def conflict(code):
    return PersistenceError(code, 409, "Stored version or submission conflicts")


def make_engine(settings: Settings):
    return create_engine(
        settings.database_url.get_secret_value(), pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"connect_timeout": 5,
                      "options": f"-c timezone=UTC -c statement_timeout={settings.postgres_query_timeout}"},
    )


@contextmanager
def transaction(engine):
    """One caller-owned unit of work; repositories never commit independently."""
    with Session(engine, expire_on_commit=False) as session:
        try:
            with session.begin():
                yield session
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            if getattr(exc.orig, "sqlstate", None) == "23503":
                raise PersistenceError("NOT_FOUND", 404, "Resource not found", constraint) from None
            codes = {
                "uq_users_normalized": "USERNAME_TAKEN",
                "uq_memory_key": "PREFERENCE_CONFLICT",
                "uq_trip_revision": "REVISION_CONFLICT",
                "uq_revision_submission": "IDEMPOTENCY_CONFLICT",
                "uq_message_client": "IDEMPOTENCY_CONFLICT",
                "uq_message_emission": "IDEMPOTENCY_CONFLICT",
                "uq_idempotency_key": "IDEMPOTENCY_CONFLICT",
                "uq_run_active_thread": "RUN_CONFLICT", "uq_run_active_user": "RUN_CONFLICT",
            }
            code = codes.get(constraint, "INVALID_REQUEST")
            # Includes deferred COMMIT failures; do not expose driver SQL or values.
            raise PersistenceError(code, 409 if code != "INVALID_REQUEST" else 422,
                                   "Persistence constraint rejected the transaction", constraint) from None
        except StatementError as exc:
            original = getattr(exc, "orig", None)
            state = getattr(original, "sqlstate", "") or ""
            invalid = isinstance(original, (ValueError, TypeError)) or state.startswith("22")
            raise PersistenceError("INVALID_REQUEST" if invalid else "DEPENDENCY_UNAVAILABLE",
                                   422 if invalid else 503,
                                   "Persistence value rejected" if invalid else "Persistence dependency unavailable") from None
        except SQLAlchemyError:
            raise PersistenceError("DEPENDENCY_UNAVAILABLE", 503, "Persistence dependency unavailable") from None
