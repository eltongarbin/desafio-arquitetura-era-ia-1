from __future__ import annotations

import json
import os
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime
from typing import Any, Callable

from .ports import GatewayFailure, InferencePort

TICKETS_FILE = os.environ.get("TICKETS_FILE", "/data/tickets.jsonl")
BATCH_SIZE = 150
MAX_PARALLEL_BATCHES = 8


def _tickets_in_period(start: date, end: date) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    with open(TICKETS_FILE, encoding="utf-8") as file:
        for line in file:
            ticket = json.loads(line)
            created = datetime.fromisoformat(ticket["created_at"]).date()
            if start <= created <= end:
                selected.append(ticket)
    return selected


def topics(
    start: date,
    end: date,
    *,
    inference: InferencePort,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    if start > end:
        raise ValueError("A data inicial é posterior à data final")

    selected = _tickets_in_period(start, end)
    batches = [selected[first:first + BATCH_SIZE] for first in range(0, len(selected), BATCH_SIZE)]
    results: dict[int, dict[str, Any]] = {}
    if batches and progress:
        progress(0, len(batches))

    def summarize(batch: list[dict[str, Any]]) -> dict[str, Any]:
        content = "\n".join(f"[{ticket['id']}] {ticket['text']}" for ticket in batch)
        try:
            text = inference.complete("report.topics", "topics", content, max_output_tokens=2000)
        except GatewayFailure as error:
            raise GatewayFailure(
                "AI report batch failed",
                error.status_code,
                diagnostic_code=error.diagnostic_code,
                correlation_id=error.correlation_id,
            ) from error
        try:
            payload = json.loads(text)
            if not isinstance(payload.get("topics"), list):
                raise ValueError("topics must be a list")
            return payload
        except (json.JSONDecodeError, AttributeError, ValueError) as error:
            raise RuntimeError(f"AI report batch returned invalid topic JSON: {error}") from error

    if batches:
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL_BATCHES, thread_name_prefix="topic-batch") as executor:
            batch_iter = iter(enumerate(batches))
            futures = {
                executor.submit(summarize, batch): index
                for index, batch in [next(batch_iter) for _ in range(min(len(batches), MAX_PARALLEL_BATCHES))]
            }
            finished = 0
            while futures:
                completed, _ = wait(futures, return_when=FIRST_COMPLETED)
                completed_results: list[tuple[int, dict[str, Any]]] = []
                # Observe every completed future before scheduling replacements, so a
                # failure cannot cause the remaining report batches to be queued.
                for future in completed:
                    index = futures.pop(future)
                    completed_results.append((index, future.result()))
                for index, payload in completed_results:
                    results[index] = payload
                    finished += 1
                    if progress:
                        progress(finished, len(batches))
                for _ in range(min(len(completed_results), len(batches) - len(results))):
                    try:
                        index, batch = next(batch_iter)
                    except StopIteration:
                        break
                    futures[executor.submit(summarize, batch)] = index

    totals: dict[str, dict[str, Any]] = {}
    for index in sorted(results):
        for item in results[index]["topics"]:
            if not isinstance(item, dict) or not isinstance(item.get("topic"), str):
                raise RuntimeError("AI report batch contains an invalid topic entry")
            current = totals.setdefault(item["topic"], {"count": 0, "examples": []})
            current["count"] += int(item.get("count", 0))
            current["examples"] = (current["examples"] + list(item.get("examples", [])))[:3]

    items = [
        {"topic": name, "count": data["count"], "examples": data["examples"]}
        for name, data in totals.items()
    ]
    items.sort(key=lambda topic: (-topic["count"], topic["topic"]))
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "total_tickets": len(selected),
        "topics": items,
    }
