from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable

from fastapi import HTTPException

from . import tickets
from .ports import GatewayFailure, get_inference
from .schemas import PeriodInput, Topic, TopicsReport

BATCH_SIZE = 150
MAX_PARALLEL_BATCHES = 8


def topics(period: PeriodInput, progress: Callable[[int, int], None] | None = None) -> TopicsReport:
    if period.start > period.end:
        raise HTTPException(status_code=422, detail="A data inicial é posterior à data final")

    selected = tickets.in_period(period.start, period.end)
    batches = [selected[first:first + BATCH_SIZE] for first in range(0, len(selected), BATCH_SIZE)]
    results: dict[int, dict] = {}

    def summarize(batch: list[dict]) -> dict:
        content = "\n".join(f"[{ticket['id']}] {ticket['text']}" for ticket in batch)
        try:
            text = get_inference().complete("report.topics", "topics", content, max_output_tokens=2000)
        except GatewayFailure as error:
            raise RuntimeError(f"AI report batch failed: {error}") from error
        try:
            payload = json.loads(text)
            if not isinstance(payload.get("topics"), list):
                raise ValueError("topics must be a list")
            return payload
        except (json.JSONDecodeError, AttributeError, ValueError) as error:
            raise RuntimeError(f"AI report batch returned invalid topic JSON: {error}") from error

    if batches:
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL_BATCHES, thread_name_prefix="topic-batch") as executor:
            futures = {executor.submit(summarize, batch): index for index, batch in enumerate(batches)}
            finished = 0
            for future in as_completed(futures):
                results[futures[future]] = future.result()
                finished += 1
                if progress:
                    progress(finished, len(batches))

    totals: dict[str, dict] = {}
    for index in sorted(results):
        for item in results[index]["topics"]:
            if not isinstance(item, dict) or not isinstance(item.get("topic"), str):
                raise RuntimeError("AI report batch contains an invalid topic entry")
            current = totals.setdefault(item["topic"], {"count": 0, "examples": []})
            current["count"] += int(item.get("count", 0))
            current["examples"] = (current["examples"] + list(item.get("examples", [])))[:3]

    items = [Topic(topic=name, **data) for name, data in totals.items()]
    items.sort(key=lambda topic: (-topic.count, topic.topic))
    return TopicsReport(start=period.start, end=period.end, total_tickets=len(selected), topics=items)
