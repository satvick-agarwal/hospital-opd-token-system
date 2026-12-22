import os

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import create_app


@pytest.mark.asyncio
async def test_readyz_against_live_services() -> None:
    if not (os.getenv("DATABASE_URL") and os.getenv("REDIS_URL")):
        pytest.skip("DATABASE_URL and REDIS_URL not set for live integration check")

    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "postgres": "ok", "redis": "ok"}
