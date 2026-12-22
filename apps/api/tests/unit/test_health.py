import pytest
from httpx import ASGITransport, AsyncClient

from app.main import create_app


@pytest.mark.asyncio
async def test_healthz_returns_ok() -> None:
    app = create_app(check_deps=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_readyz_returns_200_when_dependencies_healthy() -> None:
    async def ok_db() -> bool:
        return True

    async def ok_redis() -> bool:
        return True

    app = create_app(db_ping=ok_db, redis_ping=ok_redis, check_deps=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "postgres": "ok", "redis": "ok"}


@pytest.mark.asyncio
async def test_readyz_returns_503_when_dependency_unhealthy() -> None:
    async def ok_db() -> bool:
        return True

    async def bad_redis() -> bool:
        return False

    app = create_app(db_ping=ok_db, redis_ping=bad_redis, check_deps=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/readyz")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["postgres"] == "ok"
    assert body["redis"] == "error"
