from alembic import context
from sqlalchemy import create_engine, pool

from app.config import load_settings
from app.persistence.models import Base

target_metadata = Base.metadata


def run():
    if context.is_offline_mode():
        raise RuntimeError("Use an online migration against the isolated PostgreSQL database")
    settings = load_settings()
    try:
        engine = create_engine(
            settings.database_url.get_secret_value(), poolclass=pool.NullPool,
            hide_parameters=True,
            connect_args={"connect_timeout": 5,
                          "options": f"-c statement_timeout={settings.postgres_query_timeout}"},
        )
        try:
            with engine.connect() as connection:
                context.configure(connection=connection, target_metadata=target_metadata)
                with context.begin_transaction():
                    context.run_migrations()
        finally:
            engine.dispose()
    except Exception as exc:
        original = getattr(exc, "orig", exc)
        sqlstate = getattr(original, "sqlstate", "unavailable")
        raise RuntimeError(f"Migration failed ({type(original).__name__}, SQLSTATE {sqlstate}); check migration configuration") from None


run()
