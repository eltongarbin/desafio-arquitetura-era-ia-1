from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from gateway import service


@pytest.fixture
def configured_gateway(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    config = {
        "retry": {
            "attempts_per_destination": 2,
            "backoff_seconds": 0,
            "max_total_seconds": 2,
            "upstream_timeout_seconds": 1,
        },
        "capability_policies": {
            "ticket.classify": {
                "upstream_timeout_seconds": 0.25,
                "max_total_seconds": 0.75,
            }
        },
        "models": {
            "openai_large": {
                "provider": "openai",
                "model": "gpt-fake-large",
                "input_usd_per_million": 2.5,
                "output_usd_per_million": 10.0,
            },
            "anthropic_large": {
                "provider": "anthropic",
                "model": "claude-fake-large",
                "input_usd_per_million": 3.0,
                "output_usd_per_million": 15.0,
            },
        },
        "capabilities": {
            "ticket.classify": ["openai_large", "anthropic_large"],
            "ticket.extract": ["openai_large", "anthropic_large"],
            "ticket.suggest": ["anthropic_large", "openai_large"],
            "report.topics": ["anthropic_large", "openai_large"],
        },
        "keys": {"test-key": {"max_budget_usd": 1.0, "requests_per_minute": 600}},
    }
    monkeypatch.setattr(service, "CONFIG", config)
    monkeypatch.setattr(service, "ledger", service.KeyLedger())
    return config


def test_required_redis_ledger_rejects_missing_url() -> None:
    with pytest.raises(RuntimeError, match="REDIS_URL is required"):
        service._ledger_from_environment({"REDIS_REQUIRED": "true"})


def test_required_redis_ledger_fails_closed_when_ping_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class UnavailableRedisLedger:
        def __init__(self, _: str) -> None:
            pass

        def ping(self) -> bool:
            return False

    monkeypatch.setattr(service, "RedisKeyLedger", UnavailableRedisLedger)
    with pytest.raises(RuntimeError, match="Redis quota storage is unavailable"):
        service._ledger_from_environment(
            {"REDIS_REQUIRED": "true", "REDIS_URL": "redis://unavailable/0"}
        )


def test_missing_redis_remains_available_for_explicit_local_mode() -> None:
    assert isinstance(service._ledger_from_environment({}), service.KeyLedger)


def test_required_redis_ledger_normalizes_ping_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenRedisLedger:
        def __init__(self, _: str) -> None:
            pass

        def ping(self) -> bool:
            raise ConnectionError("private Redis connection details")

    monkeypatch.setattr(service, "RedisKeyLedger", BrokenRedisLedger)
    with pytest.raises(RuntimeError, match="Redis quota storage is unavailable") as error:
        service._ledger_from_environment(
            {"REDIS_REQUIRED": "true", "REDIS_URL": "redis://unavailable/0"}
        )

    assert isinstance(error.value.__cause__, ConnectionError)
    assert "private Redis connection details" not in str(error.value)


def request(
    *, content: str = "ticket input", capability: str = "ticket.extract", stream: bool = False
) -> service.CompletionRequest:
    return service.CompletionRequest(
        capability=capability,
        task="extract order details",
        content=content,
        stream=stream,
    )


def test_classification_policy_overrides_non_streaming_timeouts_only(
    configured_gateway: dict[str, Any],
) -> None:
    classification = request(capability="ticket.classify")
    extraction = request(capability="ticket.extract")
    streamed_classification = request(capability="ticket.classify", stream=True)

    assert service._upstream_timeout_seconds(classification) == 0.25
    assert service._total_deadline_seconds(classification) == 0.75
    assert service._upstream_timeout_seconds(extraction) == 1
    assert service._total_deadline_seconds(extraction) == 2
    assert service._upstream_timeout_seconds(streamed_classification) == 1
    assert service._total_deadline_seconds(streamed_classification) == 2


def test_extraction_deadline_is_bounded_by_15_second_sync_contract() -> None:
    extraction = request(capability="ticket.extract")

    assert service._upstream_timeout_seconds(extraction) == 13
    assert service._total_deadline_seconds(extraction) == 15


def test_provider_request_passes_capability_timeout_to_httpx(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    timeouts: list[float] = []

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }

    class Client:
        def __init__(self, *, timeout: float) -> None:
            timeouts.append(timeout)

        def __enter__(self) -> Client:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def post(self, *_: Any, **__: Any) -> Response:
            return Response()

    monkeypatch.setattr(service.httpx, "Client", Client)

    service.provider_request("openai_large", request(capability="ticket.classify"))
    service.provider_request("openai_large", request(capability="ticket.extract"))

    assert timeouts == [0.25, 1]


def test_classification_retries_timeout_then_fails_over_to_equivalent_large(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def provider_request(destination: str, _: service.CompletionRequest) -> tuple[dict[str, Any], str]:
        calls.append(destination)
        if destination == "openai_large":
            raise httpx.ReadTimeout("sensitive upstream timeout")
        return {"usage": {"prompt_tokens": 10, "completion_tokens": 8}}, '{"category":"delivery","priority":"high"}'

    monkeypatch.setattr(service, "provider_request", provider_request)

    result = asyncio.run(service.complete(request(capability="ticket.classify"), "Bearer test-key"))

    assert result == {
        "text": '{"category":"delivery","priority":"high"}',
        "destination": "anthropic_large",
    }
    assert calls == ["openai_large", "openai_large", "anthropic_large"]
    assert service.ledger._reserved["test-key"] == 0
    assert service.ledger._spent["test-key"] > 0


def test_classification_exhaustion_is_sanitized_and_releases_budget(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fail_provider(destination: str, _: service.CompletionRequest) -> tuple[dict[str, Any], str]:
        calls.append(destination)
        raise httpx.ReadTimeout("sensitive upstream timeout")

    monkeypatch.setattr(service, "provider_request", fail_provider)

    with pytest.raises(HTTPException) as error:
        asyncio.run(service.complete(request(capability="ticket.classify"), "Bearer test-key"))

    assert error.value.status_code == 503
    assert error.value.detail == {"message": "All equivalent model destinations failed"}
    assert "sensitive upstream timeout" not in str(error.value.detail)
    assert calls == ["openai_large", "openai_large", "anthropic_large", "anthropic_large"]
    assert service.ledger._reserved["test-key"] == 0


def test_extraction_fails_over_only_between_equivalent_large_destinations(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def provider_request(destination: str, _: service.CompletionRequest) -> tuple[dict[str, Any], str]:
        calls.append(destination)
        if destination == "openai_large":
            raise httpx.ConnectError("sensitive upstream detail")
        return {"usage": {"prompt_tokens": 10, "completion_tokens": 8}}, '{"order_number":"#123456"}'

    monkeypatch.setattr(service, "provider_request", provider_request)

    result = asyncio.run(service.complete(request(), "Bearer test-key"))

    assert result == {"text": '{"order_number":"#123456"}', "destination": "anthropic_large"}
    assert calls == ["openai_large", "openai_large", "anthropic_large"]
    destinations = configured_gateway["capabilities"]["ticket.extract"]
    assert all("large" in configured_gateway["models"][name]["model"] for name in destinations)
    assert all("mini" not in configured_gateway["models"][name]["model"] for name in destinations)


def test_provider_429_retries_then_falls_back_without_admission_diagnostic(
    configured_gateway: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []

    def provider_request(destination: str, _: service.CompletionRequest) -> tuple[dict[str, Any], str]:
        calls.append(destination)
        if destination == "openai_large":
            request = httpx.Request("POST", "https://provider.invalid/completions")
            response = httpx.Response(429, request=request)
            raise httpx.HTTPStatusError("provider rate limit", request=request, response=response)
        return {"usage": {"prompt_tokens": 10, "completion_tokens": 8}}, "fallback-ok"

    monkeypatch.setattr(service, "provider_request", provider_request)
    payload = {
        "capability": "ticket.classify",
        "task": "classify",
        "content": "synthetic ticket",
        "stream": False,
    }

    with TestClient(service.app) as client, caplog.at_level("WARNING", logger="gateway.service"):
        response = client.post("/v1/completions", headers={"Authorization": "Bearer test-key"}, json=payload)

    assert response.status_code == 200
    assert response.json() == {"text": "fallback-ok", "destination": "anthropic_large"}
    assert calls == ["openai_large", "openai_large", "anthropic_large"]
    assert "gateway_admission_rejected" not in caplog.text


def test_budget_rejection_happens_before_any_provider_call(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    configured_gateway["keys"]["test-key"]["max_budget_usd"] = 0.000001
    provider_calls: list[str] = []
    monkeypatch.setattr(service, "provider_request", lambda *args: provider_calls.append("called"))

    with pytest.raises(HTTPException) as error:
        asyncio.run(service.complete(request(content="x" * 1000), "Bearer test-key"))

    assert error.value.status_code == 429
    assert error.value.detail == "Gateway key budget exceeded"
    assert provider_calls == []


def test_rate_limit_rejection_happens_before_a_second_provider_call(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    configured_gateway["keys"]["test-key"]["requests_per_minute"] = 1
    provider_calls: list[str] = []

    def provider_request(destination: str, _: service.CompletionRequest) -> tuple[dict[str, Any], str]:
        provider_calls.append(destination)
        return {"usage": {"prompt_tokens": 1, "completion_tokens": 1}}, "ok"

    monkeypatch.setattr(service, "provider_request", provider_request)

    asyncio.run(service.complete(request(), "Bearer test-key"))
    with pytest.raises(HTTPException) as error:
        asyncio.run(service.complete(request(), "Bearer test-key"))

    assert error.value.status_code == 429
    assert error.value.detail == "Gateway key request limit exceeded"
    assert provider_calls == ["openai_large"]


@pytest.mark.parametrize(
    ("admission_kind", "diagnostic_code", "correlation_id"),
    [
        ("budget", "admission_budget_limit", "12345678-1234-5678-1234-567812345678"),
        ("rate", "admission_request_limit", "87654321-8765-4321-8765-432187654321"),
    ],
)
def test_http_admission_rejections_log_safe_reason_and_correlation(
    configured_gateway: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    admission_kind: str,
    diagnostic_code: str,
    correlation_id: str,
) -> None:
    configured_gateway["keys"]["test-key"]["max_budget_usd"] = (
        0.000001 if admission_kind == "budget" else 1.0
    )
    configured_gateway["keys"]["test-key"]["requests_per_minute"] = (
        1 if admission_kind == "rate" else 600
    )
    monkeypatch.setattr(
        service,
        "provider_request",
        lambda *_: ({"usage": {"prompt_tokens": 1, "completion_tokens": 1}}, "ok"),
    )
    payload = {
        "capability": "ticket.extract",
        "task": "extract order details",
        "content": "PRIVATE_TICKET_CONTENT_DO_NOT_LOG",
        "stream": False,
        "max_output_tokens": 2000,
    }
    headers = {"Authorization": "Bearer test-key"}
    expected_id = correlation_id.replace("-", "")

    with TestClient(service.app) as client, caplog.at_level("WARNING", logger="gateway.service"):
        if admission_kind == "rate":
            accepted = client.post(
                "/v1/completions",
                headers={**headers, "X-Request-ID": correlation_id},
                json=payload,
            )
            assert accepted.status_code == 200
            caplog.clear()
        response = client.post(
            "/v1/completions",
            headers={**headers, "X-Request-ID": correlation_id},
            json=payload,
        )

    assert response.status_code == 429
    assert response.headers["x-request-id"] == expected_id
    assert diagnostic_code in caplog.text
    assert expected_id in caplog.text
    assert "test-key" not in caplog.text
    assert "PRIVATE_TICKET_CONTENT_DO_NOT_LOG" not in caplog.text


def test_exhausted_extraction_destinations_return_sanitized_explicit_failure(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_provider(_: str, __: service.CompletionRequest) -> tuple[dict[str, Any], str]:
        raise httpx.ConnectError("sensitive upstream payload")

    monkeypatch.setattr(service, "provider_request", fail_provider)

    with pytest.raises(HTTPException) as error:
        asyncio.run(service.complete(request(), "Bearer test-key"))

    assert error.value.status_code == 503
    assert error.value.detail == {"message": "All equivalent model destinations failed"}
    assert "sensitive upstream payload" not in str(error.value.detail)


def test_stream_deadline_before_first_attempt_is_reported_without_calling_provider(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    configured_gateway["retry"]["max_total_seconds"] = 0
    provider_calls: list[str] = []

    async def provider_stream(destination: str, _: service.CompletionRequest):
        provider_calls.append(destination)
        if False:
            yield "unreachable"

    monkeypatch.setattr(service, "provider_stream", provider_stream)

    async def collect():
        estimate = 0.001
        service.ledger.reserve("test-key", estimate)
        return [
            event
            async for event in service._stream_response(
                request(),
                "test-key",
                configured_gateway["capabilities"]["ticket.extract"],
                estimate,
            )
        ]

    events = asyncio.run(collect())

    assert events == [
        'event: error\ndata: {"message": "Gateway total deadline exceeded"}\n\n'
    ]
    assert provider_calls == []
    assert service.ledger._reserved["test-key"] == 0


def test_stream_fails_over_when_destination_fails_before_first_chunk(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    configured_gateway["retry"]["attempts_per_destination"] = 1
    provider_calls: list[str] = []

    async def provider_stream(destination: str, _: service.CompletionRequest):
        provider_calls.append(destination)
        if destination == "openai_large":
            raise RuntimeError("private provider failure")
        yield "fallback chunk"

    monkeypatch.setattr(service, "provider_stream", provider_stream)

    async def collect() -> list[str]:
        estimate = 0.1
        reservation_id = "stream-fallback"
        service.ledger.reserve("test-key", estimate, reservation_id)
        return [
            event
            async for event in service._stream_response(
                request(stream=True),
                "test-key",
                configured_gateway["capabilities"]["ticket.extract"],
                estimate,
                reservation_id,
            )
        ]

    events = asyncio.run(collect())

    assert provider_calls == ["openai_large", "anthropic_large"]
    assert events == [
        'data: {"text": "fallback chunk"}\n\n',
        "event: end\ndata: {}\n\n",
    ]
    assert all("private provider failure" not in event for event in events)
    assert service.ledger._reserved["test-key"] == 0
    assert service.ledger._spent["test-key"] == pytest.approx(0.1)


def test_stream_does_not_fail_over_after_emitting_a_chunk(
    configured_gateway: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    configured_gateway["retry"]["attempts_per_destination"] = 1
    provider_calls: list[str] = []

    async def provider_stream(destination: str, _: service.CompletionRequest):
        provider_calls.append(destination)
        if destination == "openai_large":
            yield "partial chunk"
            raise RuntimeError("private provider failure")
        yield "must not be reached"

    monkeypatch.setattr(service, "provider_stream", provider_stream)

    async def collect() -> list[str]:
        estimate = 0.1
        reservation_id = "stream-partial"
        service.ledger.reserve("test-key", estimate, reservation_id)
        return [
            event
            async for event in service._stream_response(
                request(stream=True),
                "test-key",
                configured_gateway["capabilities"]["ticket.extract"],
                estimate,
                reservation_id,
            )
        ]

    events = asyncio.run(collect())

    assert provider_calls == ["openai_large"]
    assert events == [
        'data: {"text": "partial chunk"}\n\n',
        'event: error\ndata: {"message": "Generation failed after streaming began"}\n\n',
    ]
    assert "private provider failure" not in "".join(events)
    assert "must not be reached" not in "".join(events)
    assert service.ledger._reserved["test-key"] == 0
    assert service.ledger._spent["test-key"] == pytest.approx(0.05)


def test_budget_reservations_include_concurrent_in_flight_requests(
    configured_gateway: dict[str, Any],
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    configured_gateway["keys"]["test-key"]["max_budget_usd"] = 0.1
    barrier = Barrier(2)

    def reserve() -> str:
        barrier.wait()
        try:
            service.ledger.reserve("test-key", 0.06)
            return "reserved"
        except HTTPException as error:
            assert error.status_code == 429
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: reserve(), range(2)))

    assert sorted(outcomes) == ["rejected", "reserved"]
    assert service.ledger._reserved["test-key"] == pytest.approx(0.06)


def test_settlement_preserves_overspend_and_blocks_later_admission(
    configured_gateway: dict[str, Any],
) -> None:
    configured_gateway["keys"]["test-key"]["max_budget_usd"] = 0.01
    service.ledger.reserve("test-key", 0.005)

    service.ledger.settle("test-key", 0.005, 0.02)

    assert service.ledger._spent["test-key"] == pytest.approx(0.02)
    assert service.ledger._reserved["test-key"] == 0
    with pytest.raises(HTTPException) as error:
        service.ledger.reserve("test-key", 0.0001)
    assert error.value.status_code == 429


def test_cost_estimate_includes_the_provider_task_prefix_and_all_attempt_slots(
    configured_gateway: dict[str, Any],
) -> None:
    destinations = configured_gateway["capabilities"]["ticket.extract"]
    content_only = service.estimate_cost("body", 100, destinations)
    complete_prompt = service.estimate_cost("TASK: classify\\nbody", 100, destinations)
    all_attempts = service.estimate_cost("TASK: classify\\nbody", 100, destinations, attempt_count=4)

    assert complete_prompt > content_only
    assert all_attempts == pytest.approx(complete_prompt * 4)


class _FakeStreamResponse:
    status_code = 200

    def __init__(self, lines: list[str]):
        self.lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_: Any):
        return None

    async def aread(self) -> bytes:
        return b""

    async def aiter_lines(self):
        for line in self.lines:
            yield line


class _FakeAsyncClient:
    def __init__(self, response: _FakeStreamResponse, **_: Any):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_: Any):
        return None

    def stream(self, *_: Any, **__: Any):
        return self.response


@pytest.mark.parametrize(
    ("provider", "destination", "lines", "expected"),
    [
        (
            "openai",
            "openai_large",
            ['data: {"choices":[{"delta":{"content":"hello"}}]}', "data: [DONE]"],
            ["hello"],
        ),
        (
            "anthropic",
            "anthropic_large",
            [
                'event: content_block_delta',
                'data: {"type":"content_block_delta","delta":{"text":"hello"}}',
                "",
                'event: message_stop',
                'data: {"type":"message_stop"}',
            ],
            ["hello"],
        ),
    ],
)
def test_provider_stream_accepts_only_provider_success_terminals(
    configured_gateway: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    destination: str,
    lines: list[str],
    expected: list[str],
) -> None:
    configured_gateway["models"][destination]["provider"] = provider
    monkeypatch.setattr(service.httpx, "AsyncClient", lambda **kwargs: _FakeAsyncClient(_FakeStreamResponse(lines)))

    async def collect() -> list[str]:
        return [part async for part in service.provider_stream(destination, request())]

    assert asyncio.run(collect()) == expected


@pytest.mark.parametrize(
    ("provider", "destination", "lines", "message"),
    [
        ("openai", "openai_large", ["data: {not-json}"], "malformed streaming JSON"),
        (
            "openai",
            "openai_large",
            ['data: {"choices":[{"delta":{"content":"partial"},"finish_reason":"length"}]}'],
            "truncated",
        ),
        ("openai", "openai_large", ['data: {"error":{"message":"upstream failure"}}'], "upstream failure"),
        (
            "openai",
            "openai_large",
            ['data: {"choices":[{"delta":{"content":"partial"}}]}'],
            "without an explicit success terminal",
        ),
        (
            "anthropic",
            "anthropic_large",
            ['event: message_delta', 'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"}}'],
            "truncated",
        ),
        (
            "anthropic",
            "anthropic_large",
            ['event: error', 'data: {"type":"error","error":{"message":"upstream failure"}}'],
            "upstream failure",
        ),
        (
            "anthropic",
            "anthropic_large",
            ['event: content_block_delta', 'data: {"type":"content_block_delta","delta":{"text":"partial"}}'],
            "without an explicit success terminal",
        ),
    ],
)
def test_provider_stream_rejects_malformed_errors_truncation_and_eof(
    configured_gateway: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    destination: str,
    lines: list[str],
    message: str,
) -> None:
    configured_gateway["models"][destination]["provider"] = provider
    monkeypatch.setattr(service.httpx, "AsyncClient", lambda **kwargs: _FakeAsyncClient(_FakeStreamResponse(lines)))

    async def collect() -> list[str]:
        return [part async for part in service.provider_stream(destination, request())]

    with pytest.raises(RuntimeError, match=message):
        asyncio.run(collect())
