from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, Response
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse, RedirectResponse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "app"))


@pytest.fixture
def asgi_module(monkeypatch: pytest.MonkeyPatch):
    """Load the composition root against a stub instead of executing legacy main.py."""
    legacy = types.ModuleType("helpdesk.main")
    application = FastAPI()

    @application.post("/reports/topics")
    def legacy_topics_report():
        return {"legacy": True}

    legacy.app = application  # type: ignore[attr-defined]
    monkeypatch.setenv("AI_GATEWAY_URL", "http://gateway.test")
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "test-only-key")
    monkeypatch.setitem(sys.modules, "helpdesk.main", legacy)
    monkeypatch.delitem(sys.modules, "helpdesk.asgi", raising=False)
    module = importlib.import_module("helpdesk.asgi")
    yield module
    monkeypatch.delitem(sys.modules, "helpdesk.asgi", raising=False)


def test_async_report_contract_replaces_legacy_post_and_uses_public_urls(asgi_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    post_routes = [
        route
        for route in asgi_module.app.router.routes
        if isinstance(route, APIRoute) and route.path == "/reports/topics" and "POST" in (route.methods or set())
    ]
    assert len(post_routes) == 1
    assert post_routes[0].status_code == 202

    job = SimpleNamespace(job_id="job-123", status="pending")
    monkeypatch.setattr(asgi_module._report_jobs, "submit", lambda period: job)
    response = Response()
    body = asgi_module.create_topics_report_job(
        asgi_module.PeriodInput(start="2026-08-01", end="2026-08-31"),
        response,
    )

    assert response.headers["location"] == "/reports/topics/status/job-123"
    assert response.headers["retry-after"] == "1"
    assert body == {
        "job_id": "job-123",
        "state": "pending",
        "status_url": "/reports/topics/status/job-123",
    }

    completed = SimpleNamespace(status="completed")
    monkeypatch.setattr(asgi_module._report_jobs, "get", lambda job_id: completed)
    redirect = asgi_module.get_topics_report_job("job-123")
    assert isinstance(redirect, RedirectResponse)
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/reports/topics/job-123"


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

    status = asgi_module.get_topics_report_job("job-failed")
    assert status["state"] == "failed"
    assert status["reason"] == "gateway unavailable"
    assert status["completed_batches"] == 2
    assert status["total_batches"] == 4

    result = {"start": "2026-08-01", "end": "2026-08-31", "total_tickets": 5000, "topics": []}
    completed = SimpleNamespace(status="completed", result=result, reason=None)
    monkeypatch.setattr(asgi_module._report_jobs, "get", lambda job_id: completed)
    response = asgi_module.get_topics_report_result("job-123")
    assert isinstance(response, JSONResponse)
    assert response.status_code == 200
    assert response.body == b'{"start":"2026-08-01","end":"2026-08-31","total_tickets":5000,"topics":[]}'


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


def test_reply_stream_uses_chunk_payload_and_terminal_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from helpdesk import suggestion

    inference = _Inference(_chunks)
    monkeypatch.setattr(suggestion, "get_inference", lambda: inference)

    events = asyncio.run(_collect(suggestion.stream(suggestion.TicketInput(ticket_id="T-1", text="Preciso de ajuda"))))

    assert inference.call == ("ticket.suggest", "suggest", "Preciso de ajuda")
    assert events == [
        'data: {"chunk": "Resposta"}\n\n',
        'data: {"chunk": " sugerida"}\n\n',
        'event: end\ndata: {"ticket_id": "T-1"}\n\n',
    ]


def test_reply_stream_reports_midstream_failure_without_leaking_provider_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from helpdesk import suggestion

    monkeypatch.setattr(suggestion, "get_inference", lambda: _Inference(_failure_after_chunk))

    events = asyncio.run(_collect(suggestion.stream(suggestion.TicketInput(ticket_id="T-2", text="Ajuda"))))

    assert events == [
        'data: {"chunk": "Resposta parcial"}\n\n',
        'event: error\ndata: {"ticket_id": "T-2", "message": "A geração foi interrompida"}\n\n',
    ]


async def _collect(stream):
    return [chunk.decode("utf-8") async for chunk in stream]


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

    manager = asgi_module._ReportJobManager(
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
        return SimpleNamespace(model_dump=lambda **_: {"total_tickets": 5000, "topics": []})

    monkeypatch.setattr(asgi_module.report, "topics", slow_report)
    period = asgi_module.PeriodInput(start="2026-08-01", end="2026-08-31")
    first = manager.submit(period)
    assert started.wait(timeout=1)
    second = manager.submit(period)  # queued behind the single worker

    with pytest.raises(asgi_module.HTTPException) as error:
        manager.submit(period)
    assert error.value.status_code == 503
    assert error.value.headers["Retry-After"] == "5"

    release.set()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and (first.status != "completed" or second.status != "completed"):
        time.sleep(0.01)
    assert first.status == "completed"
    assert second.status == "completed"
    assert max_active == 1
    manager._executor.shutdown(wait=True)

    expiring = asgi_module._ReportJobManager(retention_seconds=0)
    expired = asgi_module._ReportJob(job_id="expired", period=period, status="completed", finished_monotonic=time.monotonic() - 1)
    with expiring._lock:
        expiring._jobs[expired.job_id] = expired
    with pytest.raises(asgi_module.HTTPException) as missing:
        expiring.get("expired")
    assert missing.value.status_code == 404
    expiring._executor.shutdown(wait=True)


def test_gateway_adapter_rejects_stream_eof_without_terminal_event(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from helpdesk.gateway_adapter import GatewayAdapter
    from helpdesk.ports import GatewayFailure

    class Response:
        status_code = 200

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
    adapter = GatewayAdapter("http://gateway.test", "test-only-key")

    async def collect() -> list[str]:
        return [part async for part in adapter.stream("ticket.suggest", "suggest", "hello")]

    with pytest.raises(GatewayFailure, match="without a terminal event"):
        asyncio.run(collect())


def test_report_job_failure_reason_is_visible_but_sanitized(asgi_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = asgi_module._ReportJobManager()
    job = asgi_module._ReportJob(
        job_id="job-private-error",
        period=asgi_module.PeriodInput(start="2026-08-01", end="2026-08-31"),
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

    monkeypatch.setattr(asgi_module, "_report_jobs", manager)
    status = asgi_module.get_topics_report_job(job.job_id)
    assert status["state"] == "failed"
    assert status["reason"] == job.reason
