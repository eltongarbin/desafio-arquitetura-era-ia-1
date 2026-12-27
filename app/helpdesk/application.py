from __future__ import annotations

import os
from datetime import date
from typing import Any, Callable

from . import report
from .config import load_gateway_config
from .gateway_adapter import GatewayAdapter
from .llm import bind_inference
from .main import create_app
from .ports import InferencePort
from .report_job_manager import ReportJobManager
from .report_jobs import ReportJobStore
from .report_redis_store import RedisReportJobStore, store_from_environment
from .report_worker import ReportWorker


def run_report_topics(
    start: date,
    end: date,
    *,
    inference: InferencePort,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Run the shared report use case for synchronous and queued delivery."""
    return report.topics(start, end, inference=inference, progress=progress)


def _build_inference() -> GatewayAdapter:
    """Construct the process-local gateway adapter at the composition boundary."""
    inference = GatewayAdapter(load_gateway_config())
    bind_inference(inference)
    return inference


def create_report_store(
    environ: dict[str, str] | None = None,
    *,
    inference: InferencePort | None = None,
    redis_store_factory: Callable[..., RedisReportJobStore] = RedisReportJobStore,
) -> ReportJobStore:
    """Select the process-local demo store or the configured shared Redis store."""
    settings = os.environ if environ is None else environ
    required = settings.get("REDIS_REQUIRED", "false").strip().lower() in {"1", "true", "yes"}
    redis_url = settings.get("REDIS_URL")
    if required and not redis_url:
        raise RuntimeError("REDIS_URL is required when REDIS_REQUIRED is enabled")
    if not redis_url:
        if inference is None:
            raise RuntimeError("Inference port is required for process-local report jobs")
        return ReportJobManager(inference=inference, report_topics=run_report_topics)

    store = redis_store_factory(redis_url)
    if required and not store.ping():
        raise RuntimeError("Redis report-job storage is unavailable")
    return store


def create_asgi_app(environ: dict[str, str] | None = None):
    """Compose the asynchronous API process without mutating another app."""
    inference = _build_inference()
    jobs = create_report_store(environ, inference=inference)
    return create_app(
        inference=inference,
        report_topics=run_report_topics,
        report_jobs=jobs,
        asynchronous_reports=True,
    )


def create_sync_app():
    """Compose the synchronous characterization runtime with shared route logic."""
    inference = _build_inference()
    return create_app(
        inference=inference,
        report_topics=run_report_topics,
        include_streaming=False,
    )


def create_report_worker() -> ReportWorker:
    """Compose one worker process with its own configured gateway client."""
    inference = _build_inference()
    return ReportWorker(
        store_from_environment(),
        inference=inference,
        report_topics=run_report_topics,
    )
