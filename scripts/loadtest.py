"""Load test (G2): concurrent streams through the gateway versus straight to the mock provider.

The gateway does not report its own upstream time, so overhead is measured as a difference:
    gateway overhead p95 = p95(stream time via gateway) - p95(stream time direct to the same provider)
Both paths run the same request at the same concurrency, so the provider's work cancels out.

    python scripts/loadtest.py --gateway http://127.0.0.1:8000 --provider http://127.0.0.1:8081 \
        --eval-team-url http://127.0.0.1:8000/api/eval/team --concurrency 50 --waves 4

Requires EVAL_HOOKS=1 on the gateway (to create a load-test team) and the mock provider running.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from dataclasses import dataclass, field

import httpx

BODY = {
    "model": "auto",
    "stream": True,
    "messages": [
        {"role": "user", "content": "Summarise the refund policy for a damaged item in two sentences."}
    ],
}


@dataclass
class Series:
    label: str
    times_ms: list[float] = field(default_factory=list)
    errors: int = 0

    def percentile(self, pct: float) -> float:
        if not self.times_ms:
            return float("nan")
        ordered = sorted(self.times_ms)
        index = max(0, min(len(ordered) - 1, round(pct / 100 * len(ordered)) - 1))
        return ordered[index]


async def one_stream(client: httpx.AsyncClient, url: str, headers: dict[str, str], series: Series) -> None:
    start = time.perf_counter()
    try:
        async with client.stream("POST", url, json=BODY, headers=headers) as response:
            if response.status_code != 200:
                series.errors += 1
                return
            async for _ in response.aiter_bytes():
                pass
    except httpx.HTTPError:
        series.errors += 1
        return
    series.times_ms.append((time.perf_counter() - start) * 1000)


async def run_path(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], concurrency: int, waves: int, label: str
) -> Series:
    series = Series(label)
    for _ in range(waves):
        await asyncio.gather(*(one_stream(client, url, headers, series) for _ in range(concurrency)))
    return series


async def create_team(client: httpx.AsyncClient, eval_team_url: str) -> str:
    response = await client.post(eval_team_url, json={"rpm": 10_000_000})
    response.raise_for_status()
    return response.json()["api_key"]


async def main(args: argparse.Namespace) -> int:
    timeout = httpx.Timeout(30.0, connect=5.0)
    limits = httpx.Limits(
        max_connections=args.concurrency * 2, max_keepalive_connections=args.concurrency * 2
    )
    async with httpx.AsyncClient(timeout=timeout, limits=limits) as client:
        key = await create_team(client, args.eval_team_url)
        provider_url = f"{args.provider}/v1/chat/completions"
        gateway_url = f"{args.gateway}/v1/chat/completions"
        # Warm-up wave: connection pools, the first provider call and the first trace writes.
        await run_path(client, provider_url, {}, args.concurrency, 1, "warmup")
        await run_path(client, gateway_url, {"authorization": f"Bearer {key}"}, args.concurrency, 1, "warmup")
        direct = await run_path(client, provider_url, {}, args.concurrency, args.waves, "direct")
        gateway = await run_path(
            client, gateway_url, {"authorization": f"Bearer {key}"}, args.concurrency, args.waves, "gateway"
        )

    report = {
        "concurrency": args.concurrency,
        "streams_per_path": args.concurrency * args.waves,
        "direct": summarise(direct),
        "gateway": summarise(gateway),
        "gateway_overhead_p95_ms": round(gateway.percentile(95) - direct.percentile(95), 2),
        "gateway_overhead_p50_ms": round(gateway.percentile(50) - direct.percentile(50), 2),
        "target_p95_ms": 50,
        "target_met": (gateway.percentile(95) - direct.percentile(95)) < 50,
        "note": "measured in sandbox against the mock provider; not a production figure",
    }
    print(json.dumps(report, indent=2))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
            handle.write("\n")
    return 0 if report["target_met"] and gateway.errors == 0 else 1


def summarise(series: Series) -> dict[str, float | int]:
    times = series.times_ms
    return {
        "ok": len(times),
        "errors": series.errors,
        "p50_ms": round(series.percentile(50), 2),
        "p95_ms": round(series.percentile(95), 2),
        "p99_ms": round(series.percentile(99), 2),
        "mean_ms": round(statistics.fmean(times), 2) if times else float("nan"),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--gateway", default="http://127.0.0.1:8000")
    parser.add_argument("--provider", default="http://127.0.0.1:8081")
    parser.add_argument("--eval-team-url", default="http://127.0.0.1:8000/api/eval/team")
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--waves", type=int, default=4)
    parser.add_argument("--out", default="")
    sys.exit(asyncio.run(main(parser.parse_args())))
