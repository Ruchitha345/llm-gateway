"""Shared fixtures. The gateway runs in-process (FastAPI lifespan + ASGI transport); the mock provider runs
as a real HTTP server on a free port, so provider timeouts, resets and status codes behave as in
production."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import asyncpg
import httpx
import pytest
import pytest_asyncio
import redis.asyncio as redis_async
import uvicorn

from app.config import Settings, load_settings
from app.control import create_key, create_team
from app.main import create_app
from app.services import Services

ADMIN_TOKEN = "test-admin-token"
TEST_DB_ADMIN = "postgresql://postgres@localhost:5432/postgres"
TEST_DB = "postgresql://postgres@localhost:5432/tomato_test"
TEST_REDIS = "redis://localhost:6379/9"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session", autouse=True)
def _test_database() -> None:
    async def create() -> None:
        conn = await asyncpg.connect(TEST_DB_ADMIN)
        try:
            exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = 'tomato_test'")
            if not exists:
                await conn.execute("CREATE DATABASE tomato_test")
        finally:
            await conn.close()

    asyncio.run(create())


@pytest.fixture(scope="session")
def mock_url() -> AsyncIterator[str]:
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config("mock_provider.app:app", host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(200):
        try:
            httpx.get(url + "/docs", timeout=0.2)
            break
        except httpx.HTTPError:
            time.sleep(0.05)
    yield url
    server.should_exit = True
    thread.join(timeout=5)


def set_mock(mock_url: str, mode: str | None, count: int = 1, **extra: Any) -> None:
    httpx.post(f"{mock_url}/control", json={"mode": mode, "count": count, **extra}, timeout=5)


def make_settings(mock_url: str, **overrides: str) -> Settings:
    env = {
        "DATABASE_URL": TEST_DB,
        "REDIS_URL": TEST_REDIS,
        "ADMIN_TOKEN": ADMIN_TOKEN,
        "EVAL_HOOKS": "1",
        "PROVIDERS": "alpha,beta",
        "ALPHA_BASE_URL": f"{mock_url}/v1",
        "ALPHA_MODEL": "mock-strong",
        "ALPHA_INR_PER_M_IN": "50",
        "ALPHA_INR_PER_M_OUT": "150",
        "ALPHA_QUALITY": "9",
        "BETA_BASE_URL": f"{mock_url}/v1",
        "BETA_MODEL": "mock-fast",
        "BETA_INR_PER_M_IN": "10",
        "BETA_INR_PER_M_OUT": "30",
        "BETA_QUALITY": "6",
        "CONNECT_TIMEOUT_S": "1",
        "FIRST_BYTE_TIMEOUT_S": "1",
        "IDLE_TIMEOUT_S": "1",
        "RETRY_BASE_S": "0.01",
        "RETRY_CAP_S": "0.02",
        "RETRY_AFTER_MAX_S": "2",
        "BREAKER_MIN_VOLUME": "3",
        "BREAKER_COOLDOWN_S": "0.5",
        "CACHE_THRESHOLD": "0.9",
        "CACHE_TTL_S": "3600",
    }
    env.update(overrides)
    return load_settings(env)


@dataclass
class Harness:
    app: Any
    client: httpx.AsyncClient
    services: Services
    mock_url: str

    @property
    def pool(self) -> asyncpg.Pool:
        return self.services.pool

    async def team(self, **kwargs: Any) -> tuple[Any, str]:
        team = await create_team(self.pool, name=kwargs.pop("name", "t"), **kwargs)
        key = await create_key(self.pool, team.id, "test")
        return team, key

    async def chat(self, key: str, body: dict[str, Any], **headers: str) -> httpx.Response:
        return await self.client.post(
            "/v1/chat/completions", json=body, headers={"authorization": f"Bearer {key}", **headers}
        )


async def _flush_redis(url: str) -> None:
    client = redis_async.from_url(url)
    try:
        await client.flushdb()
    finally:
        await client.aclose()


@pytest_asyncio.fixture
async def make_harness(mock_url: str) -> AsyncIterator[Callable[..., Any]]:
    """Factory: build a gateway with overridden settings. Each call gets its own lifespan and clients."""
    contexts: list[Any] = []

    async def build(**overrides: str) -> Harness:
        await _flush_redis(TEST_REDIS)
        set_mock(
            mock_url, None, count=0
        )  # the mock is shared: clear any failure mode left by a previous test
        app = create_app(make_settings(mock_url, **overrides))
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        contexts.append(ctx)
        transport = httpx.ASGITransport(app=app)
        client = httpx.AsyncClient(transport=transport, base_url="http://gateway.test", timeout=30)
        contexts.append(client)
        return Harness(app=app, client=client, services=app.state.services, mock_url=mock_url)

    yield build
    for item in reversed(contexts):
        if isinstance(item, httpx.AsyncClient):
            await item.aclose()
        else:
            await item.__aexit__(None, None, None)


@pytest_asyncio.fixture
async def harness(make_harness: Callable[..., Any]) -> Harness:
    return await make_harness()
