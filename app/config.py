"""Settings come only from environment variables (12-factor); nothing is read from files."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    api_key: str
    model: str
    inr_per_m_in: float
    inr_per_m_out: float
    quality: int

    @property
    def inr_per_m_total(self) -> float:
        """Input plus output rate: a simple ordering key for the 'cheapest' policy."""
        return self.inr_per_m_in + self.inr_per_m_out


@dataclass(frozen=True)
class Settings:
    database_url: str
    redis_url: str
    admin_token: str
    eval_hooks: bool
    providers: tuple[ProviderConfig, ...]
    default_max_tokens: int
    max_body_bytes: int
    connect_timeout_s: float
    first_byte_timeout_s: float
    idle_timeout_s: float
    retries_per_provider: int
    retry_base_s: float
    retry_cap_s: float
    retry_after_max_s: float
    breaker_window_s: float
    breaker_min_volume: int
    breaker_error_rate: float
    breaker_cooldown_s: float
    cache_threshold: float
    cache_ttl_s: int
    trace_stream_maxlen: int
    stream_unread_timeout_s: float
    db_pool_max: int
    shadow_provider: str  # empty means shadow traffic is off
    shadow_sample: float  # share of eligible requests replayed in the background
    ab_variant_provider: str  # A/B test: this provider is tried first for a share of sessions
    ab_variant_percent: float  # 0 turns the A/B split off
    auth_cache_ttl_s: float
    cache_embedder: str  # 'hash' (offline stand-in) or 'minilm' (local sentence-transformers)


def _get(env: Mapping[str, str], key: str, default: str = "") -> str:
    return env.get(key, default).strip()


def _float(env: Mapping[str, str], key: str, default: float) -> float:
    return float(_get(env, key, str(default)))


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    return int(_get(env, key, str(default)))


def _providers(env: Mapping[str, str]) -> tuple[ProviderConfig, ...]:
    """Each provider is `PROVIDERS=alpha,beta` plus `ALPHA_BASE_URL`, `ALPHA_MODEL`, etc."""
    names = [n.strip().lower() for n in _get(env, "PROVIDERS").split(",") if n.strip()]
    if not names:
        raise RuntimeError("PROVIDERS must list at least one provider name")
    providers = []
    for name in names:
        prefix = name.upper().replace("-", "_")
        base_url = _get(env, f"{prefix}_BASE_URL")
        model = _get(env, f"{prefix}_MODEL")
        if not base_url or not model:
            raise RuntimeError(f"provider {name} needs {prefix}_BASE_URL and {prefix}_MODEL")
        providers.append(
            ProviderConfig(
                name=name,
                base_url=base_url.rstrip("/"),
                api_key=_get(env, f"{prefix}_API_KEY"),
                model=model,
                inr_per_m_in=_float(env, f"{prefix}_INR_PER_M_IN", 0.0),
                inr_per_m_out=_float(env, f"{prefix}_INR_PER_M_OUT", 0.0),
                quality=_int(env, f"{prefix}_QUALITY", 5),
            )
        )
    return tuple(providers)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    return Settings(
        database_url=_get(env, "DATABASE_URL", "postgresql://postgres@localhost:5432/tomato"),
        redis_url=_get(env, "REDIS_URL", "redis://localhost:6379/0"),
        admin_token=_get(env, "ADMIN_TOKEN"),
        eval_hooks=_get(env, "EVAL_HOOKS") == "1",
        providers=_providers(env),
        default_max_tokens=_int(env, "DEFAULT_MAX_TOKENS", 512),
        max_body_bytes=_int(env, "MAX_BODY_BYTES", 256_000),
        connect_timeout_s=_float(env, "CONNECT_TIMEOUT_S", 2.0),
        first_byte_timeout_s=_float(env, "FIRST_BYTE_TIMEOUT_S", 8.0),
        idle_timeout_s=_float(env, "IDLE_TIMEOUT_S", 15.0),
        retries_per_provider=_int(env, "RETRIES_PER_PROVIDER", 2),
        retry_base_s=_float(env, "RETRY_BASE_S", 0.2),
        retry_cap_s=_float(env, "RETRY_CAP_S", 2.0),
        retry_after_max_s=_float(env, "RETRY_AFTER_MAX_S", 2.0),
        breaker_window_s=_float(env, "BREAKER_WINDOW_S", 30.0),
        breaker_min_volume=_int(env, "BREAKER_MIN_VOLUME", 10),
        breaker_error_rate=_float(env, "BREAKER_ERROR_RATE", 0.5),
        breaker_cooldown_s=_float(env, "BREAKER_COOLDOWN_S", 20.0),
        cache_threshold=_float(env, "CACHE_THRESHOLD", 0.92),
        cache_ttl_s=_int(env, "CACHE_TTL_S", 3600),
        trace_stream_maxlen=_int(env, "TRACE_STREAM_MAXLEN", 100_000),
        stream_unread_timeout_s=_float(env, "STREAM_UNREAD_TIMEOUT_S", 30.0),
        db_pool_max=_int(env, "DB_POOL_MAX", 20),
        shadow_provider=_get(env, "SHADOW_PROVIDER").lower(),
        shadow_sample=_float(env, "SHADOW_SAMPLE", 0.2),
        ab_variant_provider=_get(env, "AB_VARIANT_PROVIDER").lower(),
        ab_variant_percent=_float(env, "AB_VARIANT_PERCENT", 0.0),
        auth_cache_ttl_s=_float(env, "AUTH_CACHE_TTL_S", 30.0),
        cache_embedder=_get(env, "CACHE_EMBEDDER", "hash").lower(),
    )
