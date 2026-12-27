from __future__ import annotations

import os
import sys
import uuid
from datetime import date
from pathlib import Path

import pytest
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "app"))

from helpdesk.report_jobs import (  # noqa: E402
    ReportJobCapacityExceeded,
    ReportJobNotFound,
)
from helpdesk.report_redis_store import RedisReportJobStore  # noqa: E402

REDIS_TEST_URL = os.environ.get("REDIS_TEST_URL")
pytestmark = pytest.mark.skipif(not REDIS_TEST_URL, reason="set REDIS_TEST_URL to run Redis integration checks")


@pytest.fixture
def store_pair() -> tuple[RedisReportJobStore, RedisReportJobStore]:
    prefix = f"helpdesk:test:reports:{uuid.uuid4().hex}"
    assert REDIS_TEST_URL is not None
    first = RedisReportJobStore(REDIS_TEST_URL, prefix=prefix)
    second = RedisReportJobStore(REDIS_TEST_URL, prefix=prefix)
    try:
        yield first, second
    finally:
        keys = list(first._client.scan_iter(match=f"{prefix}:*"))
        if keys:
            first._client.delete(*keys)


def _period() -> tuple[date, date]:
    return date(2026, 8, 1), date(2026, 8, 31)


def test_shared_admission_and_terminal_result_survive_store_recreation(store_pair) -> None:
    first, second = store_pair
    first.max_active_jobs = 1
    second.max_active_jobs = 1
    accepted = first.submit(*_period())

    assert second.get(accepted.job_id).status == "pending"
    with pytest.raises(ReportJobCapacityExceeded, match="temporarily exhausted"):
        second.submit(*_period())

    message = first.read_new("consumer-a", block_ms=1)
    assert message is not None
    stream_id, job_id = message
    token = "attempt-a"
    item = first.claim(job_id, token)
    assert item is not None
    assert first.complete(item, token, {"total_tickets": 3, "topics": []}) is True
    first.acknowledge(stream_id)

    restarted_store = RedisReportJobStore(
        REDIS_TEST_URL,
        prefix=first._prefix,
        max_active_jobs=1,
    )
    terminal = restarted_store.get(job_id)
    assert terminal.status == "completed"
    assert terminal.result == {"total_tickets": 3, "topics": []}
    assert (terminal.start, terminal.end) == _period()
    assert first.complete(item, token, {"total_tickets": 99, "topics": []}) is False


def test_stale_delivery_can_be_reclaimed_but_old_attempt_cannot_publish(store_pair) -> None:
    first, second = store_pair
    accepted = first.submit(*_period())
    message = first.read_new("consumer-old", block_ms=1)
    assert message is not None
    stream_id, job_id = message
    old_item = first.claim(job_id, "attempt-old")
    assert old_item is not None

    first._client.xclaim(
        first.stream_key,
        "report-workers",
        "consumer-old",
        min_idle_time=0,
        message_ids=[stream_id],
        idle=5_000,
        justid=True,
    )
    recovered = second.claim_stale("consumer-new", min_idle_ms=1_000)
    assert recovered == (stream_id, accepted.job_id)
    new_item = second.claim(job_id, "attempt-new")
    assert new_item is not None

    assert first.complete(old_item, "attempt-old", {"topics": []}) is False
    assert second.complete(new_item, "attempt-new", {"topics": [{"topic": "recovered"}]}) is True
    second.acknowledge(stream_id)
    assert first.get(job_id).result == {"topics": [{"topic": "recovered"}]}


def test_deadline_expiration_and_terminal_retention_limit(store_pair) -> None:
    first, _ = store_pair
    first.deadline_seconds = 1
    first.max_retained_jobs = 1

    expired = first.submit(*_period())
    first._client.zadd(first.active_key, {expired.job_id: 1})
    assert first.fail_expired() == 1
    assert first.get(expired.job_id).status == "failed"
    expired_message = first.read_new("expired-consumer", block_ms=1)
    assert expired_message is not None
    first.acknowledge(expired_message[0])

    completed_ids: list[str] = []
    for _ in range(2):
        job = first.submit(*_period())
        message = first.read_new(f"consumer-{len(completed_ids)}", block_ms=1)
        assert message is not None
        stream_id, job_id = message
        item = first.claim(job_id, f"attempt-{len(completed_ids)}")
        assert item is not None
        assert first.complete(item, f"attempt-{len(completed_ids)}", {"topics": []})
        first.acknowledge(stream_id)
        completed_ids.append(job.job_id)

    with pytest.raises(ReportJobNotFound, match="not found"):
        first.get(completed_ids[0])
    assert first.get(completed_ids[1]).status == "completed"
