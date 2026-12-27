from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from fastapi.responses import JSONResponse, RedirectResponse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "app"))


@pytest.fixture
def asgi_module(monkeypatch: pytest.MonkeyPatch):
    """Load the independently composed ASGI app with deterministic dependencies."""
    monkeypatch.setenv("AI_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "test-only-key")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_REQUIRED", raising=False)

    from helpdesk import application as composition
    from helpdesk import report
    from helpdesk.main import PeriodInput
    from helpdesk.report_job_manager import ReportJobManager, _ReportJob
    from helpdesk.report_jobs import ReportJobCapacityExceeded, ReportJobNotFound
    from helpdesk.report_redis_store import RedisReportJobStore

    class Inference:
        def complete(self, *_: Any, **__: Any) -> str:
            return "{}"

        async def stream(self, *_: Any, **__: Any):
            if False:
                yield ""

    monkeypatch.setattr(composition, "_build_inference", lambda: Inference())
    monkeypatch.delitem(sys.modules, "helpdesk.asgi", raising=False)
    module = importlib.import_module("helpdesk.asgi")
    module._report_jobs = module.app.state.report_jobs
    module._report_store_from_environment = lambda environ=None, *, inference=None: composition.create_report_store(
        environ,
        inference=inference,
        redis_store_factory=module.RedisReportJobStore,
    )
    module.RedisReportJobStore = RedisReportJobStore
    module._ReportJobManager = lambda **kwargs: ReportJobManager(
        report_topics=composition.run_report_topics,
        **kwargs,
    )
    module._ReportJob = _ReportJob
    module.PeriodInput = PeriodInput
    module.InvalidReportPeriod = ValueError
    module.ReportJobCapacityExceeded = ReportJobCapacityExceeded
    module.ReportJobNotFound = ReportJobNotFound
    module.report = report
    yield module
    monkeypatch.delitem(sys.modules, "helpdesk.asgi", raising=False)


def test_report_store_requires_redis_when_deployment_mode_is_enabled(asgi_module: Any) -> None:
    with pytest.raises(RuntimeError, match="REDIS_URL is required"):
        asgi_module._report_store_from_environment({"REDIS_REQUIRED": "true"})


def test_report_store_fails_closed_when_required_redis_is_unavailable(
    asgi_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class UnavailableRedisStore:
        def __init__(self, _: str) -> None:
            pass

        def ping(self) -> bool:
            return False

    monkeypatch.setattr(asgi_module, "RedisReportJobStore", UnavailableRedisStore)
    with pytest.raises(RuntimeError, match="Redis report-job storage is unavailable"):
        asgi_module._report_store_from_environment(
            {"REDIS_REQUIRED": "true", "REDIS_URL": "redis://unavailable/0"}
        )


def test_report_store_propagates_required_redis_ping_exception(
    asgi_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BrokenRedisStore:
        def __init__(self, _: str) -> None:
            pass

        def ping(self) -> bool:
            raise ConnectionError("private Redis connection details")

    monkeypatch.setattr(asgi_module, "RedisReportJobStore", BrokenRedisStore)
    with pytest.raises(ConnectionError, match="private Redis connection details"):
        asgi_module._report_store_from_environment(
            {"REDIS_REQUIRED": "true", "REDIS_URL": "redis://unavailable/0"}
        )


def test_async_report_contract_replaces_legacy_post_and_uses_public_urls(asgi_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    post_routes = [
        route
        for route in asgi_module.app.router.routes
        if isinstance(route, APIRoute) and route.path == "/reports/topics" and "POST" in (route.methods or set())
    ]
    assert len(post_routes) == 1
    assert post_routes[0].status_code == 202

    job = SimpleNamespace(
        job_id="job-123",
        status="pending",
        reason=None,
        completed_batches=0,
        total_batches=1,
        created_at="2026-08-31T12:00:00+00:00",
    )
    jobs = {"job-123": job}
    result = {"start": "2026-08-01", "end": "2026-08-31", "total_tickets": 5000, "topics": []}
    monkeypatch.setattr(asgi_module._report_jobs, "submit", lambda start, end: job)
    monkeypatch.setattr(asgi_module._report_jobs, "get", lambda job_id: jobs[job_id])

    with TestClient(asgi_module.app) as client:
        accepted = client.post(
            "/reports/topics",
            json={"start": "2026-08-01", "end": "2026-08-31"},
        )
        assert accepted.status_code == 202
        assert accepted.headers["location"] == "/reports/topics/status/job-123"
        assert accepted.headers["retry-after"] == "1"
        assert accepted.json() == {
            "job_id": "job-123",
            "state": "pending",
            "status_url": "/reports/topics/status/job-123",
        }

        pending = client.get(accepted.json()["status_url"], follow_redirects=False)
        assert pending.status_code == 200
        assert pending.json()["state"] == "pending"

        jobs["job-123"] = SimpleNamespace(status="completed", result=result, reason=None)
        completed = client.get(accepted.json()["status_url"], follow_redirects=False)
        assert completed.status_code == 303
        assert completed.headers["location"] == "/reports/topics/job-123"

        report = client.get(completed.headers["location"])
        assert report.status_code == 200
        assert report.json() == result


def test_async_report_status_exposes_failure_reason_and_result(asgi_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = SimpleNamespace(
        job_id="job-failed",
        status="failed",
        reason="gateway unavailable",
        completed_batches=2,
        total_batches=4,
        created_at="2026-08-31T12:00:00+00:00",
    )
    monkeypatch.setattr(asgi_module._report_jobs, "get", lambda job_id: failed)

    with TestClient(asgi_module.app) as client:
        status = client.get("/reports/topics/status/job-failed")
        assert status.status_code == 200
        assert status.json()["state"] == "failed"
        assert status.json()["reason"] == "gateway unavailable"
        assert status.json()["completed_batches"] == 2
        assert status.json()["total_batches"] == 4

        result = client.get("/reports/topics/job-failed")
        assert result.status_code == 409
        assert result.json() == {
            "detail": {"status": "failed", "reason": "gateway unavailable"}
        }


def test_report_job_domain_errors_are_translated_at_the_http_boundary(
    asgi_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    period = {"start": "2026-08-01", "end": "2026-08-31"}

    def invalid_period(*_: Any):
        raise asgi_module.InvalidReportPeriod("A data inicial é posterior à data final")

    def capacity_exceeded(*_: Any):
        raise asgi_module.ReportJobCapacityExceeded("Report capacity is temporarily exhausted")

    def missing_job(*_: Any):
        raise asgi_module.ReportJobNotFound("Report job not found")

    monkeypatch.setattr(asgi_module._report_jobs, "submit", invalid_period)
    with TestClient(asgi_module.app) as client:
        invalid = client.post("/reports/topics", json=period)
        assert invalid.status_code == 422
        assert invalid.json() == {"detail": "A data inicial é posterior à data final"}

        monkeypatch.setattr(asgi_module._report_jobs, "submit", capacity_exceeded)
        exhausted = client.post("/reports/topics", json=period)
        assert exhausted.status_code == 503
        assert exhausted.headers["retry-after"] == "5"
        assert exhausted.json() == {"detail": "Report capacity is temporarily exhausted"}

        monkeypatch.setattr(asgi_module._report_jobs, "get", missing_job)
        missing = client.get("/reports/topics/status/job-missing")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Report job not found"}


@pytest.mark.parametrize(
    "path",
    [
        "/tickets/classification",
        "/tickets/reply-suggestion",
        "/tickets/extraction",
    ],
)
def test_inference_unavailable_is_sanitized_at_the_http_boundary(
    asgi_module: Any,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    from helpdesk.ports import GatewayFailure

    class UnavailableInference:
        def complete(self, *_: Any, **__: Any) -> str:
            raise GatewayFailure("UPSTREAM_RESPONSE_BODY_SECRET_SENTINEL")

    monkeypatch.setattr(asgi_module.app.state, "inference", UnavailableInference())

    with TestClient(asgi_module.app) as client:
        response = client.post(path, json={"ticket_id": "T-1", "text": "Ajuda"})

    assert response.status_code == 503
    assert response.json() == {"detail": "Inference unavailable"}
    assert "UPSTREAM_RESPONSE_BODY_SECRET_SENTINEL" not in response.text


@pytest.mark.parametrize(
    ("path", "expected_detail"),
    [
        (
            "/tickets/classification",
            "Resposta de classificação não é JSON válido",
        ),
        ("/tickets/extraction", "Resposta de extração não é JSON válido"),
    ],
)
def test_invalid_inference_output_is_mapped_at_the_http_boundary(
    asgi_module: Any,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    expected_detail: str,
) -> None:
    class InvalidInference:
        def complete(self, *_: Any, **__: Any) -> str:
            return "not-json"

    monkeypatch.setattr(asgi_module.app.state, "inference", InvalidInference())

    with TestClient(asgi_module.app) as client:
        response = client.post(path, json={"ticket_id": "T-1", "text": "Ajuda"})

    assert response.status_code == 502
    assert response.json() == {"detail": expected_detail}


@pytest.mark.parametrize(
    ("path", "payload", "expected_detail"),
    [
        (
            "/tickets/classification",
            "null",
            "Resposta de classificação deve ser um objeto JSON",
        ),
        (
            "/tickets/classification",
            "[]",
            "Resposta de classificação deve ser um objeto JSON",
        ),
        (
            "/tickets/extraction",
            "null",
            "Resposta de extração deve ser um objeto JSON",
        ),
        (
            "/tickets/extraction",
            "[]",
            "Resposta de extração deve ser um objeto JSON",
        ),
    ],
)
def test_non_object_inference_json_is_mapped_as_invalid_output(
    asgi_module: Any,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    payload: str,
    expected_detail: str,
) -> None:
    class NonObjectInference:
        def complete(self, *_: Any, **__: Any) -> str:
            return payload

    monkeypatch.setattr(asgi_module.app.state, "inference", NonObjectInference())

    with TestClient(asgi_module.app) as client:
        response = client.post(path, json={"ticket_id": "T-1", "text": "Ajuda"})

    assert response.status_code == 502
    assert response.json() == {"detail": expected_detail}


class _Inference:
    def __init__(self, stream_factory):
        self.stream_factory = stream_factory
        self.call: tuple[str, str, str] | None = None

    def stream(self, capability: str, task: str, content: str):
        self.call = (capability, task, content)
        return self.stream_factory()


async def _chunks():
    yield "Resposta"
    yield " sugerida"


async def _failure_after_chunk():
    yield "Resposta parcial"
    from helpdesk.ports import GatewayFailure

    raise GatewayFailure("provider detail should not leak")


def test_reply_stream_uses_chunk_payload_and_terminal_event(
    asgi_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    inference = _Inference(_chunks)
    monkeypatch.setattr(asgi_module.app.state, "inference", inference)

    with TestClient(asgi_module.app) as client:
        response = client.post(
            "/tickets/reply-suggestion",
            json={"ticket_id": "T-1", "text": "Preciso de ajuda"},
            headers={"accept": "text/event-stream"},
        )

    assert inference.call == ("ticket.suggest", "suggest", "Preciso de ajuda")
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text == (
        'data: {"chunk": "Resposta"}\n\n'
        'data: {"chunk": " sugerida"}\n\n'
        'event: end\ndata: {"ticket_id": "T-1"}\n\n'
    )


def test_reply_stream_reports_midstream_failure_without_leaking_provider_error(
    asgi_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        asgi_module.app.state,
        "inference",
        _Inference(_failure_after_chunk),
    )

    with TestClient(asgi_module.app) as client:
        response = client.post(
            "/tickets/reply-suggestion",
            json={"ticket_id": "T-2", "text": "Ajuda"},
            headers={"accept": "text/event-stream"},
        )

    assert response.status_code == 200
    assert response.text == (
        'data: {"chunk": "Resposta parcial"}\n\n'
        'event: error\ndata: {"ticket_id": "T-2", "message": "A geração foi interrompida"}\n\n'
    )


def test_openapi_documents_replaced_and_async_report_response_schemas(asgi_module: Any) -> None:
    schema = asgi_module.app.openapi()
    expected = {
        "/tickets/classification": ("200", "Classification"),
        "/tickets/reply-suggestion": ("200", "ReplySuggestion"),
        "/tickets/extraction": ("200", "OrderData"),
        "/reports/topics": ("202", "ReportJobAccepted"),
    }

    for path, (status, model_name) in expected.items():
        response_schema = schema["paths"][path]["post"]["responses"][status]["content"]["application/json"]["schema"]
        assert response_schema["$ref"] == f"#/components/schemas/{model_name}"

    status_schema = schema["paths"]["/reports/topics/status/{job_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    result_schema = schema["paths"]["/reports/topics/{job_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert status_schema["$ref"] == "#/components/schemas/ReportJobStatus"
    assert result_schema["$ref"] == "#/components/schemas/TopicsReport"
    assert "303" in schema["paths"]["/reports/topics/status/{job_id}"]["get"]["responses"]


def test_report_manager_bounds_active_jobs_and_expires_terminal_state(
    asgi_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    inference = asgi_module.app.state.inference
    manager = asgi_module._ReportJobManager(
        inference=inference,
        max_active_jobs=2,
        max_workers=1,
        max_retained_jobs=10,
        retention_seconds=60,
    )
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    active = 0
    max_active = 0
    calls = 0

    def slow_report(*args: Any, **kwargs: Any):
        nonlocal active, max_active, calls
        assert kwargs["inference"] is inference
        with lock:
            active += 1
            calls += 1
            max_active = max(max_active, active)
            current_call = calls
        if current_call == 1:
            started.set()
        release.wait(timeout=2)
        with lock:
            active -= 1
        return {"total_tickets": 5000, "topics": []}

    monkeypatch.setattr(asgi_module.report, "topics", slow_report)
    period = asgi_module.PeriodInput(start="2026-08-01", end="2026-08-31")
    first = manager.submit(period.start, period.end)
    assert started.wait(timeout=1)
    second = manager.submit(period.start, period.end)  # queued behind the single worker

    with pytest.raises(asgi_module.ReportJobCapacityExceeded, match="temporarily exhausted"):
        manager.submit(period.start, period.end)

    release.set()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and (first.status != "completed" or second.status != "completed"):
        time.sleep(0.01)
    assert first.status == "completed"
    assert second.status == "completed"
    assert max_active == 1
    manager._executor.shutdown(wait=True)

    expiring = asgi_module._ReportJobManager(
        inference=asgi_module.app.state.inference,
        retention_seconds=0,
    )
    expired = asgi_module._ReportJob(job_id="expired", start=period.start, end=period.end, status="completed", finished_monotonic=time.monotonic() - 1)
    with expiring._lock:
        expiring._jobs[expired.job_id] = expired
    with pytest.raises(asgi_module.ReportJobNotFound, match="not found"):
        expiring.get("expired")
    expiring._executor.shutdown(wait=True)


def test_gateway_adapter_rejects_stream_eof_without_terminal_event(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from helpdesk.gateway_adapter import GatewayAdapter
    from helpdesk.ports import GatewayFailure

    class Response:
        status_code = 200
        headers: dict[str, str] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: Any):
            return None

        async def aiter_lines(self):
            yield 'data: {"text":"partial"}'

    class Client:
        def __init__(self, **_: Any):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: Any):
            return None

        def stream(self, *_: Any, **__: Any):
            return Response()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    adapter = GatewayAdapter(SimpleNamespace(gateway_url="http://gateway.test", gateway_api_key="test-only-key"))

    async def collect() -> list[str]:
        return [part async for part in adapter.stream("ticket.suggest", "suggest", "hello")]

    with pytest.raises(GatewayFailure, match="without a terminal event"):
        asyncio.run(collect())


@pytest.mark.parametrize(
    ("lines", "expected_status", "expected_diagnostic"),
    [
        (["data: null"], 502, "gateway_stream_malformed"),
        (["data: []"], 502, "gateway_stream_malformed"),
        (['data: {"text": 123}'], 502, "gateway_stream_malformed"),
        (
            ["event: error", 'data: {"message": "UPSTREAM_EVENT_SECRET_SENTINEL"}'],
            503,
            "gateway_stream_error",
        ),
    ],
)
def test_gateway_adapter_rejects_malformed_stream_payloads_safely(
    monkeypatch: pytest.MonkeyPatch,
    lines: list[str],
    expected_status: int,
    expected_diagnostic: str,
) -> None:
    import httpx
    from helpdesk.gateway_adapter import GatewayAdapter
    from helpdesk.ports import GatewayFailure

    sent_headers: dict[str, str] = {}

    class Response:
        status_code = 200
        headers: dict[str, str] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: Any):
            return None

        async def aiter_lines(self):
            for line in lines:
                yield line

    class Client:
        def __init__(self, **_: Any):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: Any):
            return None

        def stream(self, *_: Any, **kwargs: Any):
            sent_headers.update(kwargs["headers"])
            return Response()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    adapter = GatewayAdapter(SimpleNamespace(gateway_url="http://gateway.test", gateway_api_key="test-only-key"))

    async def collect() -> list[str]:
        return [part async for part in adapter.stream("ticket.suggest", "suggest", "hello")]

    with pytest.raises(GatewayFailure) as error:
        asyncio.run(collect())

    request_id = sent_headers["X-Request-ID"]
    assert len(request_id) == 32
    int(request_id, 16)
    assert error.value.status_code == expected_status
    assert error.value.diagnostic_code == expected_diagnostic
    assert error.value.correlation_id == request_id
    assert "UPSTREAM_EVENT_SECRET_SENTINEL" not in str(error.value)


@pytest.mark.parametrize(
    ("response_id", "use_response_id"),
    [
        ("12345678123412341234123412345678", True),
        ("invalid-upstream-id", False),
    ],
)
def test_gateway_adapter_stream_forwards_and_validates_correlation_id(
    monkeypatch: pytest.MonkeyPatch,
    response_id: str,
    use_response_id: bool,
) -> None:
    import httpx
    from helpdesk.gateway_adapter import GatewayAdapter
    from helpdesk.ports import GatewayFailure

    sent_headers: dict[str, str] = {}

    class Response:
        status_code = 429
        headers = {"X-Request-ID": response_id}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: Any):
            return None

    class Client:
        def __init__(self, **_: Any):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: Any):
            return None

        def stream(self, *_: Any, **kwargs: Any):
            sent_headers.update(kwargs["headers"])
            return Response()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    adapter = GatewayAdapter(SimpleNamespace(gateway_url="http://gateway.test", gateway_api_key="test-only-key"))

    async def collect() -> list[str]:
        return [part async for part in adapter.stream("ticket.suggest", "suggest", "hello")]

    with pytest.raises(GatewayFailure) as error:
        asyncio.run(collect())

    request_id = sent_headers["X-Request-ID"]
    assert len(request_id) == 32
    int(request_id, 16)
    assert error.value.status_code == 429
    assert error.value.diagnostic_code == "gateway_http_error"
    assert error.value.correlation_id == (response_id if use_response_id else request_id)
    assert "AI gateway returned HTTP status 429" == str(error.value)


def test_report_job_failure_reason_is_visible_but_sanitized(asgi_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = asgi_module._ReportJobManager(inference=asgi_module.app.state.inference)
    job = asgi_module._ReportJob(
        job_id="job-private-error",
        start=asgi_module.PeriodInput(start="2026-08-01", end="2026-08-31").start,
        end=asgi_module.PeriodInput(start="2026-08-01", end="2026-08-31").end,
    )
    with manager._lock:
        manager._jobs[job.job_id] = job

    def fail_report(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("provider secret payload")

    monkeypatch.setattr(asgi_module.report, "topics", fail_report)
    manager._run(job.job_id)

    assert job.status == "failed"
    assert job.reason == "Não foi possível gerar o relatório. Tente novamente mais tarde."
    assert "provider secret payload" not in (job.reason or "")

    asgi_module.app.state.report_jobs = manager
    with TestClient(asgi_module.app) as client:
        status = client.get(f"/reports/topics/status/{job.job_id}")
    assert status.status_code == 200
    assert status.json()["state"] == "failed"
    assert status.json()["reason"] == job.reason


@pytest.mark.parametrize(
    ("diagnostic_code", "correlation_id"),
    [
        ("admission_request_limit", "12345678123412341234123412345678"),
        ("admission_budget_limit", "87654321876543218765432187654321"),
    ],
)
def test_report_job_logs_admission_reason_without_exposing_error_details(
    asgi_module: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    diagnostic_code: str,
    correlation_id: str,
) -> None:
    from helpdesk.ports import GatewayFailure

    manager = asgi_module._ReportJobManager(inference=asgi_module.app.state.inference)
    job = asgi_module._ReportJob(
        job_id="job-diagnostic-test",
        start=asgi_module.PeriodInput(start="2026-08-01", end="2026-08-31").start,
        end=asgi_module.PeriodInput(start="2026-08-01", end="2026-08-31").end,
    )
    with manager._lock:
        manager._jobs[job.job_id] = job

    def fail_report(*args: Any, **kwargs: Any) -> None:
        raise GatewayFailure(
            "private prompt, provider body, and key must not be logged",
            429,
            diagnostic_code=diagnostic_code,
            correlation_id=correlation_id,
        )

    monkeypatch.setattr(asgi_module.report, "topics", fail_report)
    with caplog.at_level("WARNING", logger="helpdesk.report_jobs"):
        manager._run(job.job_id)

    assert job.status == "failed"
    assert job.reason == "Não foi possível gerar o relatório. Tente novamente mais tarde."
    assert diagnostic_code in caplog.text
    assert correlation_id in caplog.text
    assert "private prompt" not in caplog.text
    assert "provider body" not in caplog.text
    assert "must not be logged" not in caplog.text
    assert diagnostic_code not in (job.reason or "")
    manager._executor.shutdown(wait=True)


def test_gateway_adapter_forwards_and_preserves_correlation_id_on_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from helpdesk.gateway_adapter import GatewayAdapter
    from helpdesk.ports import GatewayFailure

    sent_headers: dict[str, str] = {}

    class Client:
        def __init__(self, **_: Any) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_: Any):
            return None

        def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]):
            sent_headers.update(headers)
            return httpx.Response(
                429,
                json={
                    "detail": "Gateway key budget exceeded",
                    "debug": "UPSTREAM_RESPONSE_BODY_SECRET_SENTINEL",
                },
                headers={"X-Request-ID": headers["X-Request-ID"]},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "Client", Client)
    adapter = GatewayAdapter(SimpleNamespace(gateway_url="http://gateway.test", gateway_api_key="test-only-key"))

    with pytest.raises(GatewayFailure) as error:
        adapter.complete("report.topics", "topics", "ticket text")

    assert error.value.diagnostic_code == "admission_budget_limit"
    assert error.value.correlation_id == sent_headers["X-Request-ID"]
    assert len(error.value.correlation_id) == 32
    assert error.value.status_code == 429
    assert "UPSTREAM_RESPONSE_BODY_SECRET_SENTINEL" not in str(error.value)


def test_report_gateway_result_matches_public_topics_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date
    from helpdesk import report

    period = SimpleNamespace(
        start=date.fromisoformat("2026-08-01"),
        end=date.fromisoformat("2026-08-31"),
    )
    tickets = [
        {"id": "TK-1", "text": "Pedido atrasado"},
        {"id": "TK-2", "text": "Pedido não enviado"},
    ]
    monkeypatch.setattr(report, "_tickets_in_period", lambda start, end: tickets)

    class Inference:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str, int]] = []

        def complete(
            self,
            capability: str,
            task: str,
            content: str,
            *,
            max_output_tokens: int,
        ) -> str:
            self.calls.append((capability, task, content, max_output_tokens))
            return (
                '{"topics":[{"topic":"Entrega atrasada","count":"2",'
                '"examples":["TK-1","TK-2"]}]}'
            )

    inference = Inference()
    progress: list[tuple[int, int]] = []

    result = report.topics(
        period.start,
        period.end,
        inference=inference,
        progress=lambda done, total: progress.append((done, total)),
    )
    assert result == {
        "start": "2026-08-01",
        "end": "2026-08-31",
        "total_tickets": 2,
        "topics": [
            {
                "topic": "Entrega atrasada",
                "count": 2,
                "examples": ["TK-1", "TK-2"],
            }
        ],
    }
    assert inference.calls == [
        (
            "report.topics",
            "topics",
            "[TK-1] Pedido atrasado\n[TK-2] Pedido não enviado",
            2000,
        )
    ]
    assert progress == [(0, 1), (1, 1)]


def test_report_job_preserves_sanitized_admission_diagnostics_from_real_batch(
    asgi_module: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from datetime import date
    from helpdesk import report
    from helpdesk.ports import GatewayFailure

    period = SimpleNamespace(
        start=date.fromisoformat("2026-08-01"),
        end=date.fromisoformat("2026-08-31"),
    )
    monkeypatch.setattr(
        report,
        "_tickets_in_period",
        lambda *_: [{"id": "TK-SYNTHETIC", "text": "synthetic ticket"}],
    )

    class FailingInference:
        def complete(self, *args: Any, **kwargs: Any) -> str:
            raise GatewayFailure(
                "PRIVATE_PROVIDER_BODY_DO_NOT_LOG",
                429,
                diagnostic_code="admission_budget_limit",
                correlation_id="87654321876543218765432187654321",
            )

    inference = FailingInference()
    manager = asgi_module._ReportJobManager(inference=inference)
    job = asgi_module._ReportJob(job_id="job-real-batch-failure", start=period.start, end=period.end)
    with manager._lock:
        manager._jobs[job.job_id] = job

    with caplog.at_level("WARNING", logger="helpdesk.report_jobs"):
        manager._run(job.job_id)

    assert job.status == "failed"
    assert job.reason == "Não foi possível gerar o relatório. Tente novamente mais tarde."
    assert "admission_budget_limit" in caplog.text
    assert "87654321876543218765432187654321" in caplog.text
    assert "PRIVATE_PROVIDER_BODY_DO_NOT_LOG" not in caplog.text
    manager._executor.shutdown(wait=True)


def test_readiness_reports_report_store_health(asgi_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(asgi_module.app) as client:
        assert client.get("/ready").status_code == 200
        monkeypatch.setattr(asgi_module._report_jobs, "ping", lambda: False)
        unavailable = client.get("/ready")

    assert unavailable.status_code == 503
    assert unavailable.json() == {"detail": {"status": "unavailable"}}
