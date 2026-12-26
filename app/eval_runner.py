"""Background eval jobs. Each job calls the gateway over HTTP, so the runs measure what production would see:
routing, guardrails, the prompt registry and the cost headers, not a shortcut around them."""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from app.evals import build_report, score_output
from app.golden import golden_refund_cases

log = logging.getLogger("tomato.eval")

DATASETS = {"refund-golden": golden_refund_cases}
JOB_QUEUE = "tomato:eval:jobs"


async def run_job(job: dict[str, Any], client: httpx.AsyncClient) -> dict[str, Any]:
    """Run every (prompt version, model, case) combination through the gateway and score it."""
    cases = DATASETS[job["dataset"]]()
    results: list[dict[str, Any]] = []
    for version in job["versions"]:
        for model in job["models"]:
            for case in cases:
                results.append(await _run_case(client, job, version, model, case))
    report = build_report(results)
    report["results"] = results
    return report


async def _run_case(
    client: httpx.AsyncClient,
    job: dict[str, Any],
    version: int,
    model: str,
    case: dict[str, Any],
) -> dict[str, Any]:
    """Run one golden case through the gateway and score it. A failed call is a wrong answer, not a crash."""
    base = {"version": version, "model": model, "case_id": case["id"]}
    started = time.perf_counter()
    try:
        response = await client.post(
            "/v1/chat/completions",
            json=_case_body(job, version, model, case),
            headers={"cache-control": "no-cache", "x-tomato-session-id": job["run_id"]},
        )
    except httpx.HTTPError as exc:
        return _failed(base, _ms(started), type(exc).__name__)
    latency = _ms(started)
    if response.status_code != 200:
        return _failed(base, latency, f"http {response.status_code}")
    served = response.headers.get("x-tomato-prompt-version", "")
    if served != f"{job['prompt_name']}@v{version}":
        return _failed(base, latency, f"served {served}")
    output = response.json()["choices"][0]["message"].get("content") or ""
    return {
        **base,
        "correct": score_output(case["expected"], output),
        "latency_ms": latency,
        "cost_inr": float(response.headers.get("x-tomato-cost-inr", "0")),
        "provider": response.headers.get("x-tomato-provider"),
        "error": None,
    }


def _case_body(job: dict[str, Any], version: int, model: str, case: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": model,
        "messages": case["messages"],
        "temperature": 0,
        "prompt": {
            "name": job["prompt_name"],
            "version": version,
            "variables": job.get("variables", {}),
        },
    }


def _failed(base: dict[str, Any], latency: float, error: str) -> dict[str, Any]:
    return {**base, "correct": False, "latency_ms": latency, "cost_inr": 0.0, "error": error}


def _ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000
