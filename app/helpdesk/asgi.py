from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import Header, HTTPException, Response
from pydantic import BaseModel
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.routing import APIRoute

from . import classification, extraction, report, suggestion
from .config import load_gateway_config
from .gateway_adapter import GatewayAdapter
from .main import app
from .ports import bind_inference
from .schemas import Classification, OrderData, PeriodInput, ReplySuggestion, TicketInput, TopicsReport


# Composition root: feature modules depend on the port, never on this adapter.
_gateway_config = load_gateway_config()
bind_inference(GatewayAdapter(_gateway_config.gateway_url, _gateway_config.gateway_api_key))


def _replace_post(
    path: str,
    endpoint: Any,
    *,
    status_code: int = 200,
    response_model: Any = None,
) -> None:
    """Replace a legacy POST handler while retaining its OpenAPI schema."""
    for index, route in enumerate(app.router.routes):
        if isinstance(route, APIRoute) and route.path == path and "POST" in (route.methods or set()):
            app.router.routes[index] = APIRoute(
                path,
                endpoint,
                methods=["POST"],
                name=endpoint.__name__,
                status_code=status_code,
                response_model=response_model,
            )
            return
    app.add_api_route(
        path,
        endpoint,
        methods=["POST"],
        status_code=status_code,
        response_model=response_model,
    )


def classify_ticket(ticket: TicketInput):
    return classification.classify(ticket)


def suggest_reply(ticket: TicketInput, accept: str | None = Header(default=None)):
    if accept and "text/event-stream" in accept:
        return StreamingResponse(
            suggestion.stream(ticket),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return suggestion.suggest(ticket)


def extract_ticket(ticket: TicketInput):
    return extraction.extract(ticket)


_replace_post("/tickets/classification", classify_ticket, response_model=Classification)
_replace_post("/tickets/reply-suggestion", suggest_reply, response_model=ReplySuggestion)
_replace_post("/tickets/extraction", extract_ticket, response_model=OrderData)


MAX_ACTIVE_REPORT_JOBS = 8
MAX_REPORT_WORKERS = 2
MAX_RETAINED_REPORT_JOBS = 256
REPORT_JOB_RETENTION_SECONDS = 600


class ReportJobAccepted(BaseModel):
    job_id: str
    state: str
    status_url: str


class ReportJobStatus(BaseModel):
    job_id: str
    state: str
    reason: str | None = None
    completed_batches: int = 0
    total_batches: int = 0
    created_at: str


@dataclass
class _ReportJob:
    job_id: str
    period: PeriodInput
    status: str = "pending"
    completed_batches: int = 0
    total_batches: int = 0
    result: dict[str, Any] | None = None
    reason: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_monotonic: float | None = None


class _ReportJobManager:
    """Bounded process-local request-reply jobs for the single-instance demo."""

    def __init__(
        self,
        *,
        max_active_jobs: int = MAX_ACTIVE_REPORT_JOBS,
        max_workers: int = MAX_REPORT_WORKERS,
        max_retained_jobs: int = MAX_RETAINED_REPORT_JOBS,
        retention_seconds: float = REPORT_JOB_RETENTION_SECONDS,
    ) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, _ReportJob] = {}
        self._max_active_jobs = max_active_jobs
        self._max_retained_jobs = max_retained_jobs
        self._retention_seconds = retention_seconds
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="report")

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

    def submit(self, period: PeriodInput) -> _ReportJob:
        if period.start > period.end:
            raise HTTPException(status_code=422, detail="A data inicial é posterior à data final")
        job = _ReportJob(job_id=str(uuid.uuid4()), period=period)
        with self._lock:
            self._prune_locked(time.monotonic())
            active_count = sum(job.status in {"pending", "running"} for job in self._jobs.values())
            if active_count >= self._max_active_jobs:
                raise HTTPException(
                    status_code=503,
                    detail="Report capacity is temporarily exhausted",
                    headers={"Retry-After": "5"},
                )
            self._jobs[job.job_id] = job
            try:
                self._executor.submit(self._run, job.job_id)
            except RuntimeError as error:
                self._jobs.pop(job.job_id, None)
                raise HTTPException(
                    status_code=503,
                    detail="Report capacity is temporarily unavailable",
                    headers={"Retry-After": "5"},
                ) from error
        return job

    def get(self, job_id: str) -> _ReportJob:
        with self._lock:
            self._prune_locked(time.monotonic())
            job = self._jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Report job not found")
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
            result = report.topics(job.period, progress=update_progress)
            with self._lock:
                job.result = result.model_dump(mode="json")
                job.status = "completed"
        except Exception:
            # Provider/gateway exceptions can contain credentials or upstream payloads.
            # Keep the failure visible without forwarding those details to callers.
            with self._lock:
                job.reason = "Não foi possível gerar o relatório. Tente novamente mais tarde."
                job.status = "failed"
        finally:
            with self._lock:
                job.finished_monotonic = time.monotonic()


_report_jobs = _ReportJobManager()


def create_topics_report_job(period: PeriodInput, response: Response):
    job = _report_jobs.submit(period)
    status_url = f"/reports/topics/status/{job.job_id}"
    response.headers["Location"] = status_url
    response.headers["Retry-After"] = "1"
    return {"job_id": job.job_id, "state": job.status, "status_url": status_url}


_replace_post(
    "/reports/topics",
    create_topics_report_job,
    status_code=202,
    response_model=ReportJobAccepted,
)


@app.get(
    "/reports/topics/status/{job_id}",
    response_model=ReportJobStatus,
    responses={303: {"description": "The completed report is available at the Location URL."}},
)
def get_topics_report_job(job_id: str):
    job = _report_jobs.get(job_id)
    if job.status == "completed":
        return RedirectResponse(url=f"/reports/topics/{job_id}", status_code=303)
    return {
        "job_id": job.job_id,
        "state": job.status,
        "reason": job.reason,
        "completed_batches": job.completed_batches,
        "total_batches": job.total_batches,
        "created_at": job.created_at,
    }


@app.get(
    "/reports/topics/{job_id}",
    response_model=TopicsReport,
    responses={409: {"description": "The report failed or is not complete."}},
)
def get_topics_report_result(job_id: str):
    job = _report_jobs.get(job_id)
    if job.status == "failed":
        raise HTTPException(status_code=409, detail={"status": "failed", "reason": job.reason})
    if job.status != "completed" or job.result is None:
        raise HTTPException(status_code=409, detail={"status": job.status, "reason": "Report is not complete"})
    return JSONResponse(content=job.result)
