from __future__ import annotations

import logging
import signal
import threading
import time
import uuid
from typing import Any, Callable

from .ports import GatewayFailure, InferencePort
from .report_jobs import (
    REPORT_JOB_DEADLINE_SECONDS,
    ReportJobNotFound,
    ReportWorkItem,
    ReportWorkerStore,
)

logger = logging.getLogger("helpdesk.report_worker")
HEARTBEAT_SECONDS = 1.0
STALE_MESSAGE_IDLE_MS = 5_000


class _LeaseLost(RuntimeError):
    pass


class ReportWorker:
    """Single-slot worker; additional replicas share the Redis consumer group."""

    def __init__(
        self,
        store: ReportWorkerStore,
        *,
        inference: InferencePort,
        report_topics: Callable[..., dict[str, Any]],
        consumer: str | None = None,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
    ) -> None:
        self.store = store
        self.inference = inference
        self.report_topics = report_topics
        self.consumer = consumer or f"report-worker-{uuid.uuid4().hex}"
        self.heartbeat_seconds = heartbeat_seconds
        self._stopping = threading.Event()

    def stop(self) -> None:
        self._stopping.set()

    def run(self) -> None:
        while not self._stopping.is_set():
            try:
                self.store.fail_expired()
                message = self.store.claim_stale(
                    self.consumer,
                    min_idle_ms=STALE_MESSAGE_IDLE_MS,
                )
                if message is None:
                    message = self.store.read_new(self.consumer, block_ms=1000)
                if message is None:
                    self.store.trim_stream()
                    continue
                stream_id, job_id = message
                self.process(stream_id, job_id)
            except Exception as error:
                # Redis/provider exception strings may contain request or upstream data.
                logger.warning("report_worker_loop_error error_type=%s", type(error).__name__)
                self._stopping.wait(1.0)

    def process(self, stream_id: str, job_id: str) -> None:
        if not job_id:
            self.store.acknowledge(stream_id)
            return

        attempt_token = uuid.uuid4().hex
        try:
            item = self.store.claim(job_id, attempt_token)
        except Exception as error:
            logger.warning("report_job_claim_failed job_id=%s error_type=%s", job_id, type(error).__name__)
            return
        if item is None:
            self._ack_if_terminal(stream_id, job_id)
            return
        if item.stream_id != stream_id:
            # Do not acknowledge a different delivery; it may be owned by another worker.
            logger.warning("report_job_stream_id_mismatch job_id=%s", job_id)
            return

        deadline_seconds = getattr(self.store, "deadline_seconds", REPORT_JOB_DEADLINE_SECONDS)
        if time.time() * 1000 >= item.created_epoch_ms + deadline_seconds * 1000:
            self.store.fail_expired()
            self._ack_if_terminal(stream_id, job_id)
            return

        heartbeat_stop = threading.Event()
        lease_lost = threading.Event()
        heartbeat_thread = threading.Thread(
            target=self._heartbeat,
            args=(item, attempt_token, heartbeat_stop, lease_lost),
            name=f"report-heartbeat-{job_id[:8]}",
            daemon=True,
        )
        heartbeat_thread.start()

        def update_progress(completed: int, total: int) -> None:
            if lease_lost.is_set():
                raise _LeaseLost("report worker lease was lost")
            if time.time() * 1000 >= item.created_epoch_ms + deadline_seconds * 1000:
                self.store.fail_expired()
                raise _LeaseLost("report deadline elapsed")
            if not self.store.progress(job_id, attempt_token, completed, total):
                lease_lost.set()
                raise _LeaseLost("report worker lease was lost")

        try:
            result = self.report_topics(
                item.start,
                item.end,
                inference=self.inference,
                progress=update_progress,
            )
            published = self.store.complete(item, attempt_token, result)
            if published:
                self.store.acknowledge(stream_id)
            else:
                self._ack_if_terminal(stream_id, job_id)
        except _LeaseLost:
            logger.warning("report_job_lease_lost job_id=%s", job_id)
        except Exception as error:
            self._log_failure(job_id, error)
            try:
                failed = self.store.fail(item, attempt_token)
                if failed:
                    self.store.acknowledge(stream_id)
                else:
                    self._ack_if_terminal(stream_id, job_id)
            except Exception as store_error:
                logger.warning(
                    "report_job_terminal_update_failed job_id=%s error_type=%s",
                    job_id,
                    type(store_error).__name__,
                )
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=2.0)

    def _heartbeat(
        self,
        item: ReportWorkItem,
        attempt_token: str,
        stop: threading.Event,
        lease_lost: threading.Event,
    ) -> None:
        deadline_seconds = getattr(self.store, "deadline_seconds", REPORT_JOB_DEADLINE_SECONDS)
        deadline_epoch_ms = item.created_epoch_ms + deadline_seconds * 1000
        while not stop.wait(self.heartbeat_seconds):
            if time.time() * 1000 >= deadline_epoch_ms:
                try:
                    self.store.fail_expired()
                except Exception as error:
                    logger.warning("report_job_deadline_update_failed job_id=%s error_type=%s", item.job_id, type(error).__name__)
                return
            try:
                if not self.store.heartbeat(item, attempt_token, self.consumer):
                    lease_lost.set()
                    return
            except Exception as error:
                logger.warning("report_job_heartbeat_failed job_id=%s error_type=%s", item.job_id, type(error).__name__)

    def _ack_if_terminal(self, stream_id: str, job_id: str) -> None:
        try:
            job = self.store.get(job_id)
        except ReportJobNotFound:
            self.store.acknowledge(stream_id)
            return
        if job.status in {"completed", "failed"}:
            self.store.acknowledge(stream_id)

    @staticmethod
    def _log_failure(job_id: str, error: Exception) -> None:
        if isinstance(error, GatewayFailure):
            diagnostic_code = error.diagnostic_code if error.diagnostic_code in {
                "admission_budget_limit",
                "admission_request_limit",
                "admission_rejected",
            } else "gateway_failure"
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
            return
        logger.warning("report_job_failed job_id=%s error_type=%s", job_id, type(error).__name__)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from .application import create_report_worker

    worker = create_report_worker()

    def request_stop(*_: Any) -> None:
        worker.stop()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    worker.run()


if __name__ == "__main__":
    main()
