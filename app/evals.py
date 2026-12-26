"""Eval scoring and reporting. Runs are executed by eval_runner.py, through the gateway itself."""

from __future__ import annotations

import json
import re
import statistics
from typing import Any


def score_output(expected: dict[str, Any], output: str) -> bool:
    """Match modes: exact, contains, regex, and json_field (one field of a JSON reply equals a value)."""
    mode = expected["mode"]
    if mode == "exact":
        return output.strip() == str(expected["value"]).strip()
    if mode == "contains":
        return str(expected["value"]).lower() in output.lower()
    if mode == "regex":
        return re.search(str(expected["value"]), output) is not None
    if mode == "json_field":
        try:
            parsed = json.loads(output)
        except ValueError:
            return False
        return isinstance(parsed, dict) and parsed.get(expected["path"]) == expected["value"]
    raise ValueError(f"unknown match mode {mode!r}")


def build_report(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Accuracy, p50 latency and INR cost per (prompt version, model), plus the winning version.

    Winner rule: highest mean accuracy across models; ties go to lower mean cost, then lower p50 latency.
    """
    cells: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for result in results:
        cells.setdefault((result["version"], result["model"]), []).append(result)
    rows = []
    for (version, model), items in sorted(cells.items()):
        latencies = [i["latency_ms"] for i in items]
        rows.append(
            {
                "version": version,
                "model": model,
                "cases": len(items),
                "accuracy": round(sum(i["correct"] for i in items) / len(items), 4),
                "p50_latency_ms": round(statistics.median(latencies), 1),
                "total_cost_inr": round(sum(i["cost_inr"] for i in items), 6),
                "cost_per_case_inr": round(sum(i["cost_inr"] for i in items) / len(items), 6),
                "errors": sum(1 for i in items if i.get("error")),
            }
        )
    return {
        "cells": rows,
        "winner": _winner(rows),
        "errored_cases": sum(row["errors"] for row in rows),
        "note": "measured through the gateway; mock providers are synthetic",
    }


def _winner(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Only versions whose every case ran cleanly can win. A version with errors is not comparable."""
    clean: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        if row["errors"] == 0:
            clean.setdefault(row["version"], []).append(row)
    if not clean:
        return None
    summary = [
        {
            "version": version,
            "mean_accuracy": statistics.mean(r["accuracy"] for r in group),
            "mean_cost_inr": statistics.mean(r["cost_per_case_inr"] for r in group),
            "p50_latency_ms": statistics.median(r["p50_latency_ms"] for r in group),
        }
        for version, group in clean.items()
    ]
    best = min(summary, key=lambda s: (-s["mean_accuracy"], s["mean_cost_inr"], s["p50_latency_ms"]))
    return {
        **best,
        "mean_accuracy": round(best["mean_accuracy"], 4),
        "mean_cost_inr": round(best["mean_cost_inr"], 6),
    }
