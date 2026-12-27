from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable

from .ports import GatewayFailure, InferencePort
from .report_jobs import (
    MAX_ACTIVE_REPORT_JOBS,
    MAX_RETAINED_REPORT_JOBS,
    REPORT_JOB_RETENTION_SECONDS,
    ReportJobCapacityExceeded,
    ReportJobNotFound,
)

logger = logging.getLogger("helpdesk.report_jobs")
_ADMISSION_DIAGNOSTIC_CODES = {
    "admission_budget_limit",
    "admission_request_limit",
    "admission_rejected",
}
MAX_REPORT_WORKERS = 2


@dataclass
class _ReportJob:
    job_id: str
    start: date
    end: date
    status: str = "pending"
    completed_batches: int = 0
    total_batches: int = 0
    result: dict[str, Any] | None = None
    reason: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_monotonic: float | None = None


class ReportJobManager:
    """Bounded process-local request-reply implementation for single-instance use."""

    def __init__(
        self,
        *,
        inference: InferencePort,
        report_topics: Callable[..., dict[str, Any]],
        max_active_jobs: int = MAX_ACTIVE_REPORT_JOBS,
        max_workers: int = MAX_REPORT_WORKERS,
        max_retained_jobs: int = MAX_RETAINED_REPORT_JOBS,
        retention_seconds: float = REPORT_JOB_RETENTION_SECONDS,
    ) -> None:
        self._inference = inference
        self._report_topics = report_topics
        self._lock = threading.Lock()
        self._jobs: dict[str, _ReportJob] = {}
        self._max_active_jobs = max_active_jobs
        self._max_retained_jobs = max_retained_jobs
        self._retention_seconds = retention_seconds
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="report")

    def ping(self) -> bool:
        return True

    def _prune_locked(self, now: float) -> None:
        terminal = [
            job
            for job in self._jobs.values()
            if job.status in {"completed", "failed"} and job.finished_monotonic is not None
        ]
        expired_ids = {
            job.job_id
            for job in terminal
            if now - job.finished_monotonic >= self._retention_seconds
        }
        for job_id in expired_ids:
            self._jobs.pop(job_id, None)

        retained = sorted(
            (
                job
                for job in self._jobs.values()
                if job.status in {"completed", "failed"} and job.finished_monotonic is not None
            ),
            key=lambda job: job.finished_monotonic or 0,
        )
        for job in retained[: max(0, len(retained) - self._max_retained_jobs)]:
            self._jobs.pop(job.job_id, None)

    def submit(self, start: date, end: date) -> _ReportJob:
        if start > end:
            raise ValueError("A data inicial é posterior à data final")
        job = _ReportJob(job_id=str(uuid.uuid4()), start=start, end=end)
        with self._lock:
            self._prune_locked(time.monotonic())
            active_count = sum(job.status in {"pending", "running"} for job in self._jobs.values())
            if active_count >= self._max_active_jobs:
                raise ReportJobCapacityExceeded("Report capacity is temporarily exhausted")
            self._jobs[job.job_id] = job
            try:
                self._executor.submit(self._run, job.job_id)
            except RuntimeError as error:
                self._jobs.pop(job.job_id, None)
                raise ReportJobCapacityExceeded(
                    "Report capacity is temporarily unavailable"
                ) from error
        return job

    def get(self, job_id: str) -> _ReportJob:
        with self._lock:
            self._prune_locked(time.monotonic())
            job = self._jobs.get(job_id)
        if job is None:
            raise ReportJobNotFound("Report job not found")
        return job

    def _run(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job.status = "running"

        def update_progress(done: int, total: int) -> None:
            with self._lock:
                job.completed_batches = done
                job.total_batches = total

        try:
            result = self._report_topics(
                job.start,
                job.end,
                inference=self._inference,
                progress=update_progress,
            )
            with self._lock:
                job.result = result
                job.status = "completed"
        except Exception as error:
            # Provider/gateway exceptions may contain credentials or upstream payloads.
            # Log only bounded diagnostic metadata; keep caller-facing details generic.
            if isinstance(error, GatewayFailure):
                diagnostic_code = (
                    error.diagnostic_code
                    if error.diagnostic_code in _ADMISSION_DIAGNOSTIC_CODES
                    else "gateway_failure"
                )
                try:
                    correlation_id = uuid.UUID(error.correlation_id).hex
                except (ValueError, AttributeError, TypeError):
                    correlation_id = "unavailable"
                logger.warning(
                    "report_job_failed job_id=%s status_code=%s diagnostic_code=%s correlation_id=%s",
                    job_id,
                    error.status_code,
                    diagnostic_code,
                    correlation_id,
                )
            else:
                logger.warning("report_job_failed job_id=%s error_type=%s", job_id, type(error).__name__)
            with self._lock:
                job.reason = "Não foi possível gerar o relatório. Tente novamente mais tarde."
                job.status = "failed"
        finally:
            with self._lock:
                job.finished_monotonic = time.monotonic()
