import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

PingFn = Callable[[], Awaitable[bool]]


def create_app(
    *,
    db_ping: PingFn | None = None,
    redis_ping: PingFn | None = None,
    check_deps: bool = True,
) -> FastAPI:
    """Create the FastAPI application with health and readiness endpoints."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine: AsyncEngine | None = None
        redis_client: Redis | None = None

        if check_deps:
            database_url = os.getenv(
                "DATABASE_URL",
                "postgresql+asyncpg://postgres:postgres@postgres:5432/hospital_token",
            )
            redis_url = os.getenv("REDIS_URL", "redis://redis:6379/0")
            engine = create_async_engine(database_url, pool_pre_ping=True)
            redis_client = Redis.from_url(redis_url, decode_responses=True)

        app.state.db_engine = engine
        app.state.redis = redis_client
        try:
            yield
        finally:
            if redis_client is not None:
                await redis_client.aclose()
            if engine is not None:
                await engine.dispose()

    app = FastAPI(title="Hospital OPD Token API", version="0.1.0", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        pg_ok = await _check_postgres(app, db_ping)
        redis_ok = await _check_redis(app, redis_ping)
        status_code = 200 if (pg_ok and redis_ok) else 503
        return JSONResponse(
            status_code=status_code,
            content={
                "status": "ready" if (pg_ok and redis_ok) else "not_ready",
                "postgres": "ok" if pg_ok else "error",
                "redis": "ok" if redis_ok else "error",
            },
        )

    return app


async def _check_postgres(app: FastAPI, override: PingFn | None) -> bool:
    if override is not None:
        return await override()
    engine: AsyncEngine | None = getattr(app.state, "db_engine", None)
    if engine is None:
        return False
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _check_redis(app: FastAPI, override: PingFn | None) -> bool:
    if override is not None:
        return await override()
    redis_client: Redis | None = getattr(app.state, "redis", None)
    if redis_client is None:
        return False
    try:
        return bool(await redis_client.ping())
    except Exception:
        return False


app = create_app()
