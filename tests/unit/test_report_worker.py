from __future__ import annotations

import sys
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "app"))

from helpdesk import report_worker  # noqa: E402
from helpdesk.ports import GatewayFailure  # noqa: E402
from helpdesk.report_jobs import ReportJobNotFound, ReportWorkItem  # noqa: E402


class _Store:
    deadline_seconds = 58

    def __init__(self, *, progress_result: bool = True, complete_result: bool = True) -> None:
        self.item = ReportWorkItem(
            job_id="job-123",
            start=date(2026, 8, 1),
            end=date(2026, 8, 31),
            created_at="2026-08-31T12:00:00+00:00",
            created_epoch_ms=int(time.time() * 1000),
            stream_id="1-0",
        )
        self.progress_result = progress_result
        self.complete_result = complete_result
        self.completed: dict[str, Any] | None = None
        self.failed = False
        self.acknowledged: list[str] = []

    def claim(self, job_id: str, attempt_token: str) -> ReportWorkItem:
        assert job_id == self.item.job_id
        return self.item

    def progress(self, job_id: str, attempt_token: str, completed: int, total: int) -> bool:
        return self.progress_result

    def heartbeat(self, item: ReportWorkItem, attempt_token: str, consumer: str) -> bool:
        return True

    def complete(self, item: ReportWorkItem, attempt_token: str, result: dict[str, Any]) -> bool:
        self.completed = result
        return self.complete_result

    def fail(self, item: ReportWorkItem, attempt_token: str) -> bool:
        self.failed = True
        return True

    def fail_expired(self) -> int:
        return 0

    def acknowledge(self, stream_id: str) -> None:
        self.acknowledged.append(stream_id)

    def get(self, job_id: str) -> Any:
        return SimpleNamespace(status="running")


def test_worker_publishes_result_and_acknowledges_only_after_commit() -> None:
    store = _Store()
    inference = SimpleNamespace()

    def generate(start: date, end: date, *, inference: Any, progress: Any):
        assert inference is worker.inference
        progress(1, 1)
        return {"total_tickets": 2, "topics": []}

    worker = report_worker.ReportWorker(
        store,
        inference=inference,
        report_topics=generate,
        consumer="worker-test",
        heartbeat_seconds=60,
    )
    worker.process("1-0", "job-123")

    assert store.completed == {"total_tickets": 2, "topics": []}
    assert store.acknowledged == ["1-0"]
    assert store.failed is False


def test_worker_does_not_publish_or_ack_after_lease_loss() -> None:
    store = _Store(progress_result=False)

    def generate(start: date, end: date, *, inference: Any, progress: Any):
        progress(1, 1)
        raise AssertionError("progress callback should stop report scheduling")

    worker = report_worker.ReportWorker(
        store,
        inference=SimpleNamespace(),
        report_topics=generate,
        consumer="worker-test",
        heartbeat_seconds=60,
    )
    worker.process("1-0", "job-123")

    assert store.completed is None
    assert store.failed is False
    assert store.acknowledged == []


def test_worker_sanitizes_failure_and_acknowledges_failure_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _Store()

    def fail(*args: Any, **kwargs: Any) -> None:
        raise GatewayFailure("PRIVATE_PROVIDER_BODY_DO_NOT_LOG", 503)

    worker = report_worker.ReportWorker(
        store,
        inference=SimpleNamespace(),
        report_topics=fail,
        consumer="worker-test",
        heartbeat_seconds=60,
    )
    with caplog.at_level("WARNING", logger="helpdesk.report_worker"):
        worker.process("1-0", "job-123")

    assert store.failed is True
    assert store.acknowledged == ["1-0"]
    assert "report_job_failed" in caplog.text
    assert "PRIVATE_PROVIDER_BODY_DO_NOT_LOG" not in caplog.text


def test_worker_uses_job_domain_error_when_acknowledging_expired_delivery() -> None:
    store = _Store()

    def missing_job(_: str):
        raise ReportJobNotFound("Report job not found")

    store.claim = lambda *_: None  # type: ignore[method-assign]
    store.get = missing_job  # type: ignore[method-assign]
    worker = report_worker.ReportWorker(
        store,
        inference=SimpleNamespace(),
        report_topics=lambda *_args, **_kwargs: {},
        consumer="worker-test",
        heartbeat_seconds=60,
    )

    worker.process("1-0", "job-expired")

    assert store.acknowledged == ["1-0"]
