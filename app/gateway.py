"""The hot path: admit -> validate -> prompt -> guardrails -> cache -> route -> fail over -> account -> trace.

Where the hot path ends: the provider response (or the first streamed byte) is the last thing that
blocks the request. Trace enqueueing, budget reconciliation after a non-stream reply and cache writes
happen off the request's critical path, or are cheap and best effort.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import asyncpg
import redis.asyncio as redis
from jsonschema import Draft202012Validator, SchemaError

from app import shadow
from app.cache import SemanticCache, cache_key
from app.config import ProviderConfig, Settings
from app.control import AuthedKey, Team
from app.errors import ApiError
from app.guardrails import (
    entity_fingerprint,
    find_blocked_topic,
    message_text,
    redact_messages,
    repair_messages,
    schema_error,
)
from app.limits import (
    BudgetExceeded,
    BudgetUnavailable,
    Limiter,
    Reservation,
    seconds_until_next_period,
)
from app.pricing import cost_inr, estimate_tokens, max_out_for_budget, to_micro, worst_case_inr
from app.registry import PromptRegistry, render, version_id
from app.resilience import CircuitBreaker, backoff_delay
from app.routing import LatencyTracker, apply_ab, order_candidates
from app.tracing import TracePublisher
from app.upstream import RETRYABLE, Attempt, OpenStream, UpstreamClient, UsageScanner

log = logging.getLogger("tomato.gateway")

CHAOS_RE = re.compile(r"^fail-provider=([a-z0-9_-]+)$")
MAX_MESSAGES = 500
PREVIEW_CHARS = 200
# Fields the gateway handles itself; everything else in the client body is forwarded (tools, temperature,
# ...).
_NOT_FORWARDED = frozenset(
    {"messages", "model", "stream", "stream_options", "prompt", "response_format", "max_tokens"}
)


@dataclass(frozen=True)
class ChatRequest:
    raw: dict[str, Any]
    messages: list[dict[str, Any]]
    model: str
    stream: bool
    max_tokens: int | None
    schema: dict[str, Any] | None
    prompt: dict[str, Any] | None
    tools: list[Any] | None


@dataclass(frozen=True)
class Prepared:
    messages: list[dict[str, Any]]  # redacted
    clean_text: str
    system_text: str
    entity: str  # hash of the raw request's numbers, IDs and dates
    cache_key: str
    tokens_in: int


@dataclass(frozen=True)
class Outcome:
    headers: dict[str, str]
    json_body: dict[str, Any] | None = None
    stream: AsyncIterator[bytes] | None = None


@dataclass
class RequestState:
    trace_id: str
    session_id: str
    team: Team
    started: float
    fallbacks: list[str] = field(default_factory=list)
    prompt_version: str | None = None
    cache_hit: bool = False
    provider: str | None = None
    model: str | None = None
    variant: str = ""  # A/B arm: A, B, or empty when the split is off
    tokens_in: int = 0
    tokens_out: int = 0
    cost_inr: float = 0.0
    preview: str = ""
    pii: tuple[str, ...] = ()
    finished: bool = False
    stream_started: bool = False  # the client began reading the stream
    abandoned: bool = False  # the reaper gave up on a stream nobody read


def parse_request(body: Any) -> ChatRequest:
    """Validate the client body. Every failure is a 400 (or 413) in OpenAI's error shape."""
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_body", "request body must be a JSON object")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ApiError(400, "missing_messages", "messages must be a non-empty list")
    if len(messages) > MAX_MESSAGES:
        raise ApiError(413, "too_many_messages", f"at most {MAX_MESSAGES} messages are allowed")
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str):
            raise ApiError(400, "invalid_message", "every message needs a string role")
    model = body.get("model") or "auto"
    if not isinstance(model, str):
        raise ApiError(400, "invalid_model", "model must be a string")
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise ApiError(400, "invalid_stream", "stream must be true or false")
    max_tokens = body.get("max_tokens")
    if max_tokens is not None and (
        not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 1
    ):
        raise ApiError(400, "invalid_max_tokens", "max_tokens must be a positive integer")
    tools = body.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise ApiError(400, "invalid_tools", "tools must be a list")
    schema = _response_schema(body.get("response_format"))
    if schema is not None and stream:
        raise ApiError(400, "unsupported_combination", "JSON schema output is not supported with stream=true")
    prompt = body.get("prompt")
    if prompt is not None and not (isinstance(prompt, dict) and isinstance(prompt.get("name"), str)):
        raise ApiError(400, "invalid_prompt", "prompt must be an object with a string name")
    return ChatRequest(body, messages, model, stream, max_tokens, schema, prompt, tools)


def _response_schema(response_format: Any) -> dict[str, Any] | None:
    if response_format is None:
        return None
    if not isinstance(response_format, dict) or response_format.get("type") != "json_schema":
        raise ApiError(
            400, "unsupported_response_format", "only response_format type json_schema is supported"
        )
    schema = (response_format.get("json_schema") or {}).get("schema")
    if not isinstance(schema, dict):
        raise ApiError(400, "invalid_schema", "json_schema.schema must be an object")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ApiError(400, "invalid_schema", f"json_schema is not valid: {exc.message}") from exc
    return schema


def _usage(data: dict[str, Any], fallback_in: int, content: str) -> tuple[int, int]:
    """Provider-reported usage wins. The estimate is only used when a provider omits usage."""
    usage = data.get("usage")
    if isinstance(usage, dict) and "prompt_tokens" in usage and "completion_tokens" in usage:
        return int(usage["prompt_tokens"]), int(usage["completion_tokens"])
    return fallback_in, estimate_tokens(content)


def _first_content(data: dict[str, Any] | None) -> str | None:
    try:
        content = data["choices"][0]["message"]["content"]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return None
    return content if isinstance(content, str) else None


def _has_tool_calls(data: dict[str, Any]) -> bool:
    try:
        return bool(data["choices"][0]["message"].get("tool_calls"))  # type: ignore[index]
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


def _store_unavailable() -> ApiError:
    return ApiError(
        503,
        "store_unavailable",
        "a required store is unavailable; try again shortly",
        error_type="server_error",
        headers={"Retry-After": "5"},
    )


def _error_event(code: str, message: str) -> bytes:
    payload = {"error": {"message": message, "type": "server_error", "param": None, "code": code}}
    return f"event: error\ndata: {json.dumps(payload)}\n\n".encode()


class Gateway:
    def __init__(
        self,
        *,
        settings: Settings,
        redis_client: redis.Redis,
        limiter: Limiter,
        cache: SemanticCache,
        registry: PromptRegistry,
        upstream: UpstreamClient,
        tracer: TracePublisher,
        pool: asyncpg.Pool | None = None,
    ) -> None:
        self._s = settings
        self._pool = pool
        self._background: set[asyncio.Task[None]] = set()
        self._redis = redis_client
        self._limiter = limiter
        self._cache = cache
        self._registry = registry
        self._upstream = upstream
        self._tracer = tracer
        self._providers = {p.name: p for p in settings.providers}
        self.latency = LatencyTracker()
        self._reapers: set[asyncio.Task[None]] = set()
        self.breakers = {
            p.name: CircuitBreaker(
                window_s=settings.breaker_window_s,
                min_volume=settings.breaker_min_volume,
                error_rate=settings.breaker_error_rate,
                cooldown_s=settings.breaker_cooldown_s,
            )
            for p in settings.providers
        }

    @property
    def providers(self) -> tuple[ProviderConfig, ...]:
        return self._s.providers

    async def handle(
        self,
        body: Any,
        key: AuthedKey,
        *,
        session_id: str | None,
        chaos_header: str | None,
        no_cache: bool,
    ) -> Outcome:
        state = RequestState(
            trace_id=uuid.uuid4().hex,
            session_id=session_id or uuid.uuid4().hex,
            team=key.team,
            started=time.monotonic(),
        )
        try:
            await self._admit(key)
            request = parse_request(body)
            chaos = self._chaos_target(chaos_header)
            if request.stream:
                return await self._stream(state, request, chaos)
            outcome = await self._complete(state, request, chaos, no_cache)
            self._finish(state, 200)
            return outcome
        except ApiError as exc:
            self._finish(state, exc.status, exc.code)
            raise
        except (asyncpg.PostgresError, OSError) as exc:
            # The prompt registry or the control plane is down: refuse with a retry hint, do not 500.
            log.warning("store unavailable", extra={"trace_id": state.trace_id, "error": str(exc)})
            self._finish(state, 503, "store_unavailable")
            raise _store_unavailable() from exc
        except Exception:
            log.exception("unhandled gateway error", extra={"trace_id": state.trace_id})
            self._finish(state, 500, "internal_error")
            raise

    async def _admit(self, key: AuthedKey) -> None:
        """Per-key requests-per-minute check. Raises 429 with Retry-After when the window is full."""
        retry_after = await self._limiter.check_rpm(key.key_hash, key.team.rpm)
        if retry_after is not None:
            raise ApiError(
                429,
                "rate_limit_exceeded",
                f"rate limit of {key.team.rpm} requests per minute exceeded for this key",
                error_type="rate_limit_error",
                headers={"Retry-After": str(retry_after)},
            )

    def _chaos_target(self, header: str | None) -> str | None:
        """The chaos hook only exists when EVAL_HOOKS=1; otherwise the header is ignored entirely."""
        if not header or not self._s.eval_hooks:
            return None
        match = CHAOS_RE.match(header.strip())
        if not match:
            raise ApiError(400, "invalid_chaos_header", "expected X-Tomato-Chaos: fail-provider=<name>")
        name = match.group(1)
        if name not in self._providers:
            raise ApiError(400, "unknown_provider", f"no provider named {name}")
        return name

    async def _prepare(self, state: RequestState, request: ChatRequest) -> Prepared:
        messages, version = await self._apply_prompt(request)
        state.prompt_version = version
        user_text = message_text([m for m in messages if m.get("role") != "system"])
        if find_blocked_topic(user_text, state.team.blocked_topics):
            raise ApiError(400, "blocked_topic", "this request touches a topic blocked for your team")
        # Fingerprint the RAW text, before redaction, so numbers and IDs still count for the cache guard.
        entity = entity_fingerprint(message_text(messages))
        clean, pii = redact_messages(messages)
        clean_text = message_text(clean)
        system_text = message_text([m for m in clean if m.get("role") == "system"])
        state.preview = _preview(clean)
        state.pii = pii
        key = cache_key(
            model=request.model,
            system=system_text,
            tools=request.tools,
            temperature=request.raw.get("temperature"),
            prompt_version=version or "none",
            response_format=request.raw.get("response_format"),
        )
        return Prepared(clean, clean_text, system_text, entity, key, estimate_tokens(clean_text))

    async def _apply_prompt(self, request: ChatRequest) -> tuple[list[dict[str, Any]], str | None]:
        if request.prompt is None:
            return request.messages, None
        name = request.prompt["name"]
        pinned = request.prompt.get("version")
        if pinned is not None:
            template = await self._registry.template(name, int(pinned))
            if template is None:
                raise ApiError(
                    404,
                    "prompt_version_not_found",
                    f"{version_id(name, int(pinned))} does not exist",
                )
            version = int(pinned)
        else:
            active = await self._registry.active(name)
            if active is None:
                raise ApiError(404, "prompt_not_found", f"prompt {name} has no live version")
            version, template = active
        system = render(template, request.prompt.get("variables") or {})
        messages = [
            {"role": "system", "content": system},
            *(m for m in request.messages if m["role"] != "system"),
        ]
        return messages, version_id(name, version)

    def _candidates(self, state: RequestState, request: ChatRequest) -> list[ProviderConfig]:
        pinned = None if request.model == "auto" else request.model
        ordered = order_candidates(self._s.providers, state.team.policy, self.latency, pinned)
        if pinned is not None:
            return ordered
        ordered, state.variant = apply_ab(
            ordered, self._s.ab_variant_provider, self._s.ab_variant_percent, state.session_id
        )
        return ordered

    async def _complete(
        self, state: RequestState, request: ChatRequest, chaos: str | None, no_cache: bool
    ) -> Outcome:
        prepared = await self._prepare(state, request)
        cacheable = not (no_cache or chaos or request.tools)
        if cacheable:
            hit = await self._cache_lookup(state, prepared)
            if hit is not None:
                return hit
        candidates = self._candidates(state, request)
        calls = 2 if request.schema is not None else 1  # a schema request may need one repair call
        max_out, reservation = await self._reserve_budget(state.team, candidates, prepared, calls, request)
        try:
            provider, attempt = await self._failover(
                candidates,
                chaos,
                state,
                lambda p: self._upstream.complete(p, self._payload(request, prepared.messages, max_out)),
            )
            data = attempt.data or {}
            tokens_in, tokens_out = _usage(data, prepared.tokens_in, _first_content(data) or "")
            if request.schema is not None:
                data, extra_in, extra_out = await self._repair_if_needed(
                    request, prepared, provider, data, max_out
                )
                tokens_in += extra_in
                tokens_out += extra_out
            await self._settle(state, reservation, provider, tokens_in, tokens_out)
        except BaseException:
            await self._limiter.release(reservation)
            raise
        if cacheable and not _has_tool_calls(data):
            await self._cache.store(
                state.team.id, prepared.cache_key, prepared.clean_text, prepared.entity, data
            )
        self._maybe_shadow(state, request, prepared, provider, data, max_out)
        return Outcome(
            json_body=data,
            headers=self._headers(state, "MISS" if cacheable else "BYPASS", cost=True),
        )

    def _maybe_shadow(
        self,
        state: RequestState,
        request: ChatRequest,
        prepared: Prepared,
        primary: ProviderConfig,
        data: dict[str, Any],
        max_out: int,
    ) -> None:
        """Sample a finished non-stream answer for a background replay on the shadow provider.

        The replay never blocks or changes the client's answer, and it does not spend the team's budget.
        """
        shadow_name = self._s.shadow_provider
        candidate = self._providers.get(shadow_name)
        if candidate is None or self._pool is None or candidate.name == primary.name:
            return
        if random.random() >= self._s.shadow_sample:
            return
        task = asyncio.create_task(
            self._run_shadow(
                state,
                candidate,
                primary.name,
                request,
                prepared,
                _first_content(data) or "",
                max_out,
            )
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _run_shadow(
        self,
        state: RequestState,
        candidate: ProviderConfig,
        primary_name: str,
        request: ChatRequest,
        prepared: Prepared,
        primary_text: str,
        max_out: int,
    ) -> None:
        started = time.monotonic()
        error: str | None = None
        text = ""
        tokens_in, tokens_out = prepared.tokens_in, 0
        try:
            attempt = await self._upstream.complete(
                candidate, self._payload(request, prepared.messages, max_out)
            )
            if attempt.ok:
                text = _first_content(attempt.data) or ""
                tokens_in, tokens_out = _usage(attempt.data or {}, prepared.tokens_in, text)
            else:
                error = attempt.failure or "unknown"
        except Exception as exc:  # the replay must never escape into the event loop
            error = type(exc).__name__
        latency_ms = int((time.monotonic() - started) * 1000)
        score = shadow.similarity(primary_text, text) if error is None else 0.0
        row = {
            "trace_id": state.trace_id,
            "team_id": state.team.id,
            "primary_provider": primary_name,
            "shadow_provider": candidate.name,
            "similarity": round(score, 4) if error is None else None,
            "agree": (score >= shadow.AGREE_THRESHOLD) if error is None else None,
            "shadow_latency_ms": latency_ms,
            "shadow_cost_inr": cost_inr(candidate, tokens_in, tokens_out) if error is None else 0.0,
            "shadow_error": error,
            "shadow_preview": text[:PREVIEW_CHARS] if error is None else None,
        }
        try:
            assert self._pool is not None
            await shadow.store_run(self._pool, row)
        except Exception:
            log.warning("could not store shadow run", extra={"trace_id": state.trace_id}, exc_info=True)

    async def _repair_if_needed(
        self,
        request: ChatRequest,
        prepared: Prepared,
        provider: ProviderConfig,
        data: dict[str, Any],
        max_out: int,
    ) -> tuple[dict[str, Any], int, int]:
        """Exactly one automatic repair. If the second reply is still invalid, the client gets a clear
        error."""
        content = _first_content(data) or ""
        error = schema_error(content, request.schema or {}) if content else "reply had no text content"
        if error is None:
            return data, 0, 0
        repaired = await self._upstream.complete(
            provider,
            self._payload(request, repair_messages(prepared.messages, content, error or ""), max_out),
        )
        if not repaired.ok:
            raise ApiError(
                502,
                "provider_failed",
                f"repair call failed: {repaired.failure}",
                error_type="server_error",
            )
        repaired_data = repaired.data or {}
        second = schema_error(_first_content(repaired_data) or "", request.schema or {})
        if second is not None:
            raise ApiError(
                502,
                "schema_validation_failed",
                f"model output failed the JSON schema after one repair: {second}",
                error_type="server_error",
            )
        extra_in, extra_out = _usage(repaired_data, prepared.tokens_in, _first_content(repaired_data) or "")
        return repaired_data, extra_in, extra_out

    async def _cache_lookup(self, state: RequestState, prepared: Prepared) -> Outcome | None:
        try:
            hit = await self._cache.lookup(
                state.team.id, prepared.cache_key, prepared.clean_text, prepared.entity
            )
        except (asyncpg.PostgresError, OSError) as exc:
            log.warning("cache lookup failed; serving from providers", extra={"error": str(exc)})
            return None
        if hit is None:
            return None
        state.cache_hit = True
        state.provider = "cache"
        self._finish(state, 200)
        return Outcome(json_body=hit.response, headers=self._headers(state, "HIT", cost=True))

    async def _reserve_budget(
        self,
        team: Team,
        candidates: list[ProviderConfig],
        prepared: Prepared,
        calls: int,
        request: ChatRequest,
    ) -> tuple[int, Reservation]:
        """Clamp max_tokens to what is left, then reserve the worst-case cost before any provider call."""
        try:
            max_out = await self._size_completion(team, candidates, prepared, calls, request)
            worst = worst_case_inr(candidates, prepared.tokens_in * calls, max_out * calls)
            reservation = await self._limiter.reserve(
                team, to_micro(worst), (prepared.tokens_in + max_out) * calls
            )
        except BudgetExceeded as exc:
            raise ApiError(
                429,
                "budget_exceeded",
                f"the team's {exc.dimension} budget is used up for this month",
                error_type="rate_limit_error",
                headers={"Retry-After": str(exc.retry_after_s)},
            ) from exc
        except BudgetUnavailable as exc:
            raise ApiError(
                503,
                "budget_unavailable",
                "budget service is down, so spend is refused",
                error_type="server_error",
                headers={"Retry-After": "5"},
            ) from exc
        return max_out, reservation

    async def _size_completion(
        self,
        team: Team,
        candidates: list[ProviderConfig],
        prepared: Prepared,
        calls: int,
        request: ChatRequest,
    ) -> int:
        max_out = request.max_tokens or self._s.default_max_tokens
        if team.budget_inr is None and team.budget_tokens is None:
            return max_out
        usage = await self._limiter.usage(team)
        if team.budget_inr is not None:
            remaining = team.budget_inr - usage["inr_used"]
            max_out = min(max_out, max_out_for_budget(candidates, prepared.tokens_in, remaining / calls))
        if team.budget_tokens is not None:
            remaining_tokens = team.budget_tokens - int(usage["tokens_used"])
            max_out = min(max_out, remaining_tokens // calls - prepared.tokens_in)
        if max_out < 1:
            raise BudgetExceeded("completion", seconds_until_next_period(datetime.now(UTC)))
        return max_out

    async def _failover(
        self,
        candidates: list[ProviderConfig],
        chaos: str | None,
        state: RequestState,
        call: Callable[[ProviderConfig], Awaitable[Any]],
    ) -> tuple[ProviderConfig, Any]:
        """Try providers in policy order. Returns the first success or raises a clear error."""
        for provider in candidates:
            if chaos == provider.name:
                # Chaos is per request: it does not touch the breaker, so the next request still tries this
                # provider.
                state.fallbacks.append(f"{provider.name}:chaos")
                continue
            if await self._is_killed(provider.name):
                state.fallbacks.append(f"{provider.name}:killed")
                continue
            result = await self._attempt_with_retries(provider, call, state)
            if result is not None:
                return provider, result
        raise ApiError(
            503,
            "all_providers_unavailable",
            "every provider failed or is circuit-broken; try again shortly",
            error_type="server_error",
            headers={"Retry-After": "5"},
        )

    async def _attempt_with_retries(
        self,
        provider: ProviderConfig,
        call: Callable[[ProviderConfig], Awaitable[Any]],
        state: RequestState,
    ) -> Any | None:
        breaker = self.breakers[provider.name]
        for attempt_no in range(self._s.retries_per_provider + 1):
            admission = breaker.allow()
            if not admission:
                state.fallbacks.append(f"{provider.name}:circuit_open")
                return None
            started = time.monotonic()
            try:
                result = await call(provider)
            except BaseException:
                breaker.release(admission)  # a client that hangs up is not a provider failure
                raise
            elapsed_ms = (time.monotonic() - started) * 1000
            await self._count_attempt(provider.name, result.ok)
            if result.ok:
                breaker.record(admission, True)
                self.latency.record(provider.name, elapsed_ms)
                return result
            if result.failure == "client_error":
                breaker.record(admission, True)  # the provider answered correctly; the request is at fault
                raise ApiError(
                    400,
                    "provider_rejected",
                    _provider_message(result),
                    error_type="invalid_request_error",
                )
            breaker.record(admission, False)
            state.fallbacks.append(f"{provider.name}:{result.failure}")
            if result.failure not in RETRYABLE or attempt_no == self._s.retries_per_provider:
                return None
            delay = self._retry_delay(attempt_no, result.retry_after)
            if delay is None:
                return None  # Retry-After is longer than we are willing to wait: fail over instead
            await asyncio.sleep(delay)
        return None

    def _retry_delay(self, attempt_no: int, retry_after: float | None) -> float | None:
        if retry_after is not None:
            return retry_after if retry_after <= self._s.retry_after_max_s else None
        return backoff_delay(attempt_no, base_s=self._s.retry_base_s, cap_s=self._s.retry_cap_s)

    async def _is_killed(self, name: str) -> bool:
        try:
            return bool(await self._redis.exists(f"provider:killed:{name}"))
        except redis.RedisError:
            return False  # the kill switch is a demo control, so a Redis outage must not stop traffic

    async def _count_attempt(self, name: str, ok: bool) -> None:
        minute = int(time.time() // 60)
        key = f"attempts:{name}:{minute}"
        try:
            await self._redis.hincrby(key, "ok" if ok else "fail", 1)
            await self._redis.expire(key, 1200)
        except redis.RedisError:
            pass

    def _payload(self, request: ChatRequest, messages: list[dict[str, Any]], max_out: int) -> dict[str, Any]:
        forwarded = {k: v for k, v in request.raw.items() if k not in _NOT_FORWARDED}
        return {**forwarded, "messages": messages, "max_tokens": max_out}

    async def _settle(
        self,
        state: RequestState,
        reservation: Reservation,
        provider: ProviderConfig,
        tokens_in: int,
        tokens_out: int,
    ) -> None:
        cost = cost_inr(provider, tokens_in, tokens_out)
        await self._limiter.reconcile(reservation, to_micro(cost), tokens_in + tokens_out)
        state.provider = provider.name
        state.model = provider.model
        state.tokens_in = tokens_in
        state.tokens_out = tokens_out
        state.cost_inr = cost

    async def _stream(self, state: RequestState, request: ChatRequest, chaos: str | None) -> Outcome:
        prepared = await self._prepare(state, request)
        candidates = self._candidates(state, request)
        max_out, reservation = await self._reserve_budget(state.team, candidates, prepared, 1, request)
        payload = self._payload(request, prepared.messages, max_out)
        try:
            provider, opened = await self._failover(
                candidates, chaos, state, lambda p: self._upstream.open_stream(p, payload)
            )
        except BaseException:
            await self._limiter.release(reservation)
            raise
        state.provider = provider.name
        state.model = provider.model
        self._schedule_unread_reaper(state, provider, opened, reservation, prepared, max_out)
        return Outcome(
            headers=self._headers(state, "BYPASS", cost=False),
            stream=self._relay(state, provider, opened, reservation, prepared, max_out),
        )

    def _schedule_unread_reaper(
        self,
        state: RequestState,
        provider: ProviderConfig,
        opened: OpenStream,
        reservation: Reservation,
        prepared: Prepared,
        max_out: int,
    ) -> None:
        """A stream whose body is never read would hold its reservation forever, because the relay's
        cleanup only runs once the body has started. The reaper settles it after a timeout."""
        task = asyncio.create_task(
            self._reap_unread_stream(state, provider, opened, reservation, prepared, max_out)
        )
        self._reapers.add(task)
        task.add_done_callback(self._reapers.discard)

    async def _reap_unread_stream(
        self,
        state: RequestState,
        provider: ProviderConfig,
        opened: OpenStream,
        reservation: Reservation,
        prepared: Prepared,
        max_out: int,
    ) -> None:
        await asyncio.sleep(self._s.stream_unread_timeout_s)
        if state.stream_started:
            return
        state.abandoned = True
        await opened.close()
        # The provider may already be generating, so bill the worst case rather than under-count.
        await self._settle(state, reservation, provider, prepared.tokens_in, max_out)
        self._finish(state, 499, "stream_not_read")

    async def _relay(
        self,
        state: RequestState,
        provider: ProviderConfig,
        opened: OpenStream,
        reservation: Reservation,
        prepared: Prepared,
        max_out: int,
    ) -> AsyncIterator[bytes]:
        """Pass the provider's SSE bytes through. After the first byte there is no fallback: any failure
        ends the stream with an error event and [DONE], so the client always gets a clean end."""
        if state.abandoned:
            return  # the reaper already settled this stream
        state.stream_started = True
        scanner = UsageScanner()
        status = 499  # assumed client disconnect unless the stream reaches its end
        error: str | None = None
        try:
            scanner.feed(opened.first)
            yield opened.first
            async for chunk in opened.remaining():
                scanner.feed(chunk)
                yield chunk
            scanner.finish()
            status = 200
        except Exception as exc:  # noqa: BLE001 - every failure after the first byte ends cleanly
            log.warning("stream ended early", extra={"trace_id": state.trace_id, "error": str(exc)})
            status = 502
            error = "stream_interrupted"
            yield _error_event(
                "stream_interrupted", "the provider stream ended early; no completion was produced"
            )
            yield b"data: [DONE]\n\n"
        finally:
            await opened.close()
            await self._settle_stream(state, provider, reservation, prepared, max_out, scanner)
            self._finish(state, status, error)

    async def _settle_stream(
        self,
        state: RequestState,
        provider: ProviderConfig,
        reservation: Reservation,
        prepared: Prepared,
        max_out: int,
        scanner: UsageScanner,
    ) -> None:
        """Bill the provider's reported usage. Without it (a cut or abandoned stream) bill the worst case."""
        if scanner.usage and "prompt_tokens" in scanner.usage and "completion_tokens" in scanner.usage:
            tokens_in = int(scanner.usage["prompt_tokens"])
            tokens_out = int(scanner.usage["completion_tokens"])
        else:
            tokens_in, tokens_out = prepared.tokens_in, max_out
        await self._settle(state, reservation, provider, tokens_in, tokens_out)

    def _headers(self, state: RequestState, cache: str, *, cost: bool) -> dict[str, str]:
        headers = {
            "x-tomato-trace-id": state.trace_id,
            "x-tomato-session-id": state.session_id,
            "x-tomato-provider": state.provider or "none",
            "x-tomato-cache": cache,
            "x-tomato-prompt-version": state.prompt_version or "none",
            "x-tomato-fallbacks": ",".join(state.fallbacks) or "none",
        }
        if state.variant:
            headers["x-tomato-variant"] = state.variant
        if cost:
            headers["x-tomato-cost-inr"] = f"{state.cost_inr:.6f}"
        return headers

    def _finish(self, state: RequestState, status: int, error: str | None = None) -> None:
        if state.finished:
            return
        state.finished = True
        self._tracer.publish(
            {
                "trace_id": state.trace_id,
                "session_id": state.session_id,
                "team_id": state.team.id,
                "policy": state.team.policy,
                "provider": state.provider,
                "model": state.model,
                "prompt_version": state.prompt_version,
                "tokens_in": state.tokens_in,
                "tokens_out": state.tokens_out,
                "cost_inr": state.cost_inr,
                "latency_ms": int((time.monotonic() - state.started) * 1000),
                "cache_hit": state.cache_hit,
                "fallbacks": ",".join(state.fallbacks),
                "status": status,
                "error": error,
                "preview": state.preview,
                "created_at": datetime.now(UTC).isoformat(),
            }
        )


def _preview(messages: list[dict[str, Any]]) -> str:
    """The trace stores a REDACTED preview of the last user message, never the raw text."""
    for message in reversed(messages):
        if message.get("role") == "user" and isinstance(message.get("content"), str):
            return message["content"][:PREVIEW_CHARS]
    return ""


def _provider_message(attempt: Attempt) -> str:
    error = (attempt.data or {}).get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return f"provider rejected the request: {error['message'][:300]}"
    return "provider rejected the request"
