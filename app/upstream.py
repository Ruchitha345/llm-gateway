"""Calls to OpenAI-compatible providers. Each failure is classified so the gateway knows whether to retry or
fall back."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import ProviderConfig, Settings

# Failures worth retrying on the same provider. Auth errors and bad bodies go straight to fallback.
RETRYABLE = frozenset({"timeout", "connect", "http_429", "http_5xx", "first_byte_timeout"})


@dataclass(frozen=True)
class Attempt:
    failure: str | None = None  # None means success
    status: int = 200
    data: dict[str, Any] | None = None
    retry_after: float | None = None

    @property
    def ok(self) -> bool:
        return self.failure is None


class OpenStream:
    """A provider stream whose first chunk has arrived. From here on the gateway can no longer fall back."""

    ok = True

    def __init__(self, response: httpx.Response, chunks: AsyncIterator[bytes], first: bytes) -> None:
        self._response = response
        self._chunks = chunks
        self.first = first

    async def remaining(self) -> AsyncIterator[bytes]:
        async for chunk in self._chunks:
            yield chunk

    async def close(self) -> None:
        await self._response.aclose()


def parse_retry_after(value: str | None) -> float | None:
    """Supports the seconds form of Retry-After. The HTTP-date form is treated as absent."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _classify_status(status: int) -> str:
    if status == 429:
        return "http_429"
    if status >= 500:
        return "http_5xx"
    if status in (401, 403):
        return "http_auth"
    return "client_error"  # the request itself is at fault; falling back would not help


def _safe_json(response: httpx.Response) -> dict[str, Any] | None:
    try:
        value = response.json()
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _is_error_body(chunk: bytes) -> bool:
    """A 200 whose first bytes are an error object, not a completion."""
    return b'"error"' in chunk and b'"choices"' not in chunk and b'"delta"' not in chunk


class UsageScanner:
    """Finds the `usage` object in an SSE byte stream without holding the whole stream in memory."""

    def __init__(self) -> None:
        self._buffer = b""
        self.usage: dict[str, Any] | None = None

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        *lines, self._buffer = self._buffer.split(b"\n")
        for line in lines:
            self._scan(line)

    def finish(self) -> None:
        self._scan(self._buffer)
        self._buffer = b""

    def _scan(self, line: bytes) -> None:
        if not line.startswith(b"data:") or b'"usage"' not in line:
            return
        try:
            event = json.loads(line[5:])
        except ValueError:
            return
        if isinstance(event, dict) and isinstance(event.get("usage"), dict):
            self.usage = event["usage"]


class UpstreamClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=settings.connect_timeout_s,
                read=settings.idle_timeout_s,  # between-chunk (idle) timeout for streams
                write=10.0,
                pool=5.0,
            ),
            limits=httpx.Limits(max_connections=500, max_keepalive_connections=100),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _url(provider: ProviderConfig) -> str:
        return f"{provider.base_url}/chat/completions"

    @staticmethod
    def _headers(provider: ProviderConfig) -> dict[str, str]:
        # The stream is relayed byte for byte, so ask for an uncompressed body.
        headers = {"content-type": "application/json", "accept-encoding": "identity"}
        if provider.api_key:  # local mocks run without a key; an empty Bearer value is an illegal header
            headers["authorization"] = f"Bearer {provider.api_key}"
        return headers

    async def complete(self, provider: ProviderConfig, payload: dict[str, Any]) -> Attempt:
        body = {**payload, "model": provider.model, "stream": False}
        try:
            response = await self._client.post(
                self._url(provider), json=body, headers=self._headers(provider)
            )
        except httpx.TimeoutException:
            return Attempt(failure="timeout", status=0)
        except httpx.HTTPError:
            return Attempt(failure="connect", status=0)
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        data = _safe_json(response)
        if response.status_code != 200:
            return Attempt(
                failure=_classify_status(response.status_code),
                status=response.status_code,
                data=data,
                retry_after=retry_after,
            )
        if data is None:
            return Attempt(failure="bad_json", status=200)
        if "error" in data and "choices" not in data:
            return Attempt(failure="error_body", status=200, data=data)
        return Attempt(status=200, data=data)

    async def open_stream(self, provider: ProviderConfig, payload: dict[str, Any]) -> Attempt | OpenStream:
        body = {
            **payload,
            "model": provider.model,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        request = self._client.build_request(
            "POST", self._url(provider), json=body, headers=self._headers(provider)
        )
        try:
            response = await self._client.send(request, stream=True)
        except httpx.TimeoutException:
            return Attempt(failure="timeout", status=0)
        except httpx.HTTPError:
            return Attempt(failure="connect", status=0)
        if response.status_code != 200:
            await response.aclose()
            return Attempt(
                failure=_classify_status(response.status_code),
                status=response.status_code,
                retry_after=parse_retry_after(response.headers.get("retry-after")),
            )
        chunks = response.aiter_raw().__aiter__()
        try:
            first = await asyncio.wait_for(chunks.__anext__(), timeout=self._settings.first_byte_timeout_s)
        except TimeoutError:
            await response.aclose()
            return Attempt(failure="first_byte_timeout", status=0)
        except StopAsyncIteration:
            await response.aclose()
            return Attempt(failure="empty_stream", status=200)
        except httpx.HTTPError:
            await response.aclose()
            return Attempt(failure="stream_error", status=0)
        if _is_error_body(first):
            await response.aclose()
            return Attempt(failure="error_body", status=200)
        return OpenStream(response, chunks, first)
