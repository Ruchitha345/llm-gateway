"""Long-lived dependencies, built once in the app lifespan and shared by every route."""

from __future__ import annotations

from dataclasses import dataclass

import asyncpg
import redis.asyncio as redis

from app.cache import SemanticCache
from app.config import Settings
from app.control import AuthCache
from app.gateway import Gateway
from app.limits import Limiter
from app.registry import PromptRegistry
from app.tracing import TracePublisher
from app.upstream import UpstreamClient


@dataclass
class Services:
    settings: Settings
    pool: asyncpg.Pool
    redis: redis.Redis
    limiter: Limiter
    cache: SemanticCache
    registry: PromptRegistry
    upstream: UpstreamClient
    tracer: TracePublisher
    gateway: Gateway
    auth_cache: AuthCache
