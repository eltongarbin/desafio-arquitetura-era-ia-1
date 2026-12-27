"""F3 report-job contracts shared by HTTP, orchestration, and storage."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

MAX_ACTIVE_REPORT_JOBS = 8
MAX_RETAINED_REPORT_JOBS = 256
REPORT_JOB_RETENTION_SECONDS = 600
# Leave a small scheduling margin under the public 60-second terminal-state target.
REPORT_JOB_DEADLINE_SECONDS = 58
REPORT_STREAM_GROUP = "report-workers"
REPORT_STREAM_NAME = "jobs"


class ReportJobCapacityExceeded(RuntimeError):
    """No report-job capacity is currently available."""


class ReportJobNotFound(LookupError):
    """The requested report job does not exist or has expired."""


@dataclass
class ReportWorkItem:
    job_id: str
    start: date
    end: date
    created_at: str
    created_epoch_ms: int
    stream_id: str


@dataclass
class StoredReportJob:
    job_id: str
    start: date
    end: date
    status: str
    completed_batches: int
    total_batches: int
    result: dict[str, Any] | None
    reason: str | None
    created_at: str


class ReportJobReader(Protocol):
    """Readiness and polling operations offered by any report-job store."""

    def get(self, job_id: str) -> StoredReportJob: ...

    def ping(self) -> bool: ...


class ReportJobSubmitter(Protocol):
    """Admission operation used by the HTTP request-reply endpoint."""

    def submit(self, start: date, end: date) -> StoredReportJob: ...


class ReportJobStore(ReportJobReader, ReportJobSubmitter, Protocol):
    """Complete API-facing report-job boundary."""


class ReportWorkerStore(ReportJobReader, Protocol):
    """Lease, progress, result, and stream-delivery operations for workers."""

    deadline_seconds: int

    def fail_expired(self) -> int: ...

    def claim(self, job_id: str, attempt_token: str) -> ReportWorkItem | None: ...

    def progress(self, job_id: str, attempt_token: str, completed: int, total: int) -> bool: ...

    def heartbeat(self, item: ReportWorkItem, attempt_token: str, consumer: str) -> bool: ...

    def complete(self, item: ReportWorkItem, attempt_token: str, result: dict[str, Any]) -> bool: ...

    def fail(self, item: ReportWorkItem, attempt_token: str, reason: str | None = None) -> bool: ...

    def claim_stale(self, consumer: str, *, min_idle_ms: int = 15_000) -> tuple[str, str] | None: ...

    def read_new(self, consumer: str, *, block_ms: int = 1000) -> tuple[str, str] | None: ...

    def acknowledge(self, stream_id: str) -> None: ...

    def trim_stream(self, max_length: int = 10_000) -> None: ...
