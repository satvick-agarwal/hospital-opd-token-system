import os
from typing import Any

from arq.connections import RedisSettings


async def ping_task(_ctx: dict[str, Any]) -> str:
    """Minimal worker task to verify ARQ worker wiring."""
    return "pong"


async def startup(_ctx: dict[str, Any]) -> None:
    """Worker startup hook."""


async def shutdown(_ctx: dict[str, Any]) -> None:
    """Worker shutdown hook."""


class WorkerSettings:
    """ARQ worker configuration."""

    functions = [ping_task]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(
        os.getenv("REDIS_URL", "redis://redis:6379/0")
    )
