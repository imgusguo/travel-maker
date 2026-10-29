import asyncio
import logging

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings

logger = logging.getLogger(__name__)


class Resources:
    def __init__(self, settings: Settings):
        self.timeout = settings.dependency_timeout_seconds
        self.engine = create_async_engine(
            settings.database_url.get_secret_value(),
            pool_pre_ping=True, pool_size=5, max_overflow=0, pool_timeout=self.timeout,
            hide_parameters=True,
            connect_args={
                "connect_timeout": max(1, int(self.timeout)),
                "options": f"-c statement_timeout={settings.postgres_query_timeout}",
            },
        )
        self.redis = Redis.from_url(
            settings.redis_url.get_secret_value(), decode_responses=True,
            socket_connect_timeout=self.timeout, socket_timeout=self.timeout,
            max_connections=10,
        )

    async def check(self, dependency: str) -> str:
        try:
            async with asyncio.timeout(self.timeout):
                if dependency == "postgresql":
                    async with self.engine.connect() as connection:
                        await connection.execute(text("SELECT 1"))
                else:
                    if not await self.redis.ping():
                        return "unavailable"
            return "ok"
        except Exception:
            # Do not print exception/DSN/traceback: driver errors can contain secrets.
            logger.warning("Dependency check failed: %s", dependency)
            return "unavailable"

    async def readiness(self) -> dict[str, str]:
        postgres, redis = await asyncio.gather(self.check("postgresql"), self.check("redis"))
        return {"postgresql": postgres, "redis": redis}

    async def close(self) -> None:
        try:
            await self.redis.aclose()
        finally:
            await self.engine.dispose()
