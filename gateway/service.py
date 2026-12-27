from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import yaml
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

CONFIG = yaml.safe_load(Path(__file__).with_name("config.yaml").read_text(encoding="utf-8"))
PROVIDER_URL = os.getenv("FAKE_PROVIDER_URL", "http://provider-fake:8090").rstrip("/")
PROVIDER_KEYS = {
    "openai": os.getenv("FAKE_OPENAI_KEY", "sk-fake-openai-0001"),
    "anthropic": os.getenv("FAKE_ANTHROPIC_KEY", "sk-ant-fake-0001"),
}

logger = logging.getLogger(__name__)
_request_correlation_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "gateway_request_correlation_id", default="unavailable"
)
_ADMISSION_FAILURE_CODES = {
    "Gateway key request limit exceeded": "admission_request_limit",
    "Gateway key budget exceeded": "admission_budget_limit",
}


def _normalized_correlation_id(value: str | None) -> str:
    try:
        return uuid.UUID(value or "").hex
    except (ValueError, AttributeError, TypeError):
        return uuid.uuid4().hex


class CompletionRequest(BaseModel):
    capability: str
    task: str = Field(min_length=1)
    content: str = Field(min_length=1)
    stream: bool = False
    max_output_tokens: int = Field(default=2000, ge=1, le=4096)


def _capability_policy(request: CompletionRequest) -> dict[str, Any]:
    if request.stream:
        return {}
    return CONFIG.get("capability_policies", {}).get(request.capability, {})


def _upstream_timeout_seconds(request: CompletionRequest) -> float:
    return float(
        _capability_policy(request).get(
            "upstream_timeout_seconds", CONFIG["retry"]["upstream_timeout_seconds"]
        )
    )


def _total_deadline_seconds(request: CompletionRequest) -> float:
    return float(
        _capability_policy(request).get("max_total_seconds", CONFIG["retry"]["max_total_seconds"])
    )


class KeyLedger:
    """In-memory virtual-key budget with separate in-flight reservations."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._spent: dict[str, float] = defaultdict(float)
        self._reserved: dict[str, float] = defaultdict(float)
        self._requests: dict[str, deque[float]] = defaultdict(deque)
        self._reservations: dict[str, dict[str, float]] = defaultdict(dict)

    def ping(self) -> bool:
        return True

    def reserve(self, key: str, estimated_cost: float, reservation_id: str | None = None) -> str:
        policy = CONFIG["keys"].get(key)
        if policy is None:
            raise HTTPException(status_code=401, detail="Unknown gateway key")
        if estimated_cost < 0:
            raise ValueError("estimated cost cannot be negative")
        track_reservation = reservation_id is not None
        reservation_id = reservation_id or uuid.uuid4().hex
        now = time.monotonic()
        with self._lock:
            recent = self._requests[key]
            while recent and now - recent[0] >= 60:
                recent.popleft()
            if len(recent) >= int(policy["requests_per_minute"]):
                raise HTTPException(status_code=429, detail="Gateway key request limit exceeded")
            if self._spent[key] + self._reserved[key] + estimated_cost > float(policy["max_budget_usd"]):
                raise HTTPException(status_code=429, detail="Gateway key budget exceeded")
            recent.append(now)
            self._reserved[key] += estimated_cost
            if track_reservation:
                self._reservations[key][reservation_id] = estimated_cost
        return reservation_id

    def settle(
        self,
        key: str,
        estimate: float,
        actual: float,
        reservation_id: str | None = None,
    ) -> None:
        if estimate < 0:
            raise ValueError("estimate cannot be negative")
        if actual < 0:
            raise ValueError("actual cost cannot be negative")
        with self._lock:
            if reservation_id is not None:
                reserved = self._reservations[key].pop(reservation_id, None)
                if reserved is None:
                    return  # The reservation was already settled or expired.
                self._reserved[key] = max(0.0, self._reserved[key] - reserved)
            else:
                self._reserved[key] = max(0.0, self._reserved[key] - estimate)
            # Preserve the measured amount, even when it reveals an overspend.
            self._spent[key] += actual


class RedisKeyLedger:
    """Shared atomic quotas; stale reservations are conservatively charged."""

    RESERVATION_TTL_MS = 120_000

    _RESERVE_LUA = """
    local now = tonumber(ARGV[1])
    local request_id = ARGV[2]
    local request_limit = tonumber(ARGV[3])
    local budget_limit = tonumber(ARGV[4])
    local estimate = tonumber(ARGV[5])
    local reservation_ttl = tonumber(ARGV[6])
    local stale = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', now)
    for _, stale_id in ipairs(stale) do
      local stale_amount = tonumber(redis.call('HGET', KEYS[3], stale_id) or '0')
      if stale_amount > 0 then
        redis.call('HINCRBYFLOAT', KEYS[1], 'reserved', -stale_amount)
        -- A crashed caller may already have incurred provider cost. Charge the
        -- conservative reservation rather than silently refunding that budget.
        redis.call('HINCRBYFLOAT', KEYS[1], 'spent', stale_amount)
      end
      redis.call('HDEL', KEYS[3], stale_id)
      redis.call('ZREM', KEYS[2], stale_id)
    end
    redis.call('ZREMRANGEBYSCORE', KEYS[4], '-inf', now - 60000)
    if redis.call('ZCARD', KEYS[4]) >= request_limit then
      return {0, 'rate'}
    end
    local spent = tonumber(redis.call('HGET', KEYS[1], 'spent') or '0')
    local reserved = tonumber(redis.call('HGET', KEYS[1], 'reserved') or '0')
    if spent + reserved + estimate > budget_limit then
      return {0, 'budget'}
    end
    redis.call('HINCRBYFLOAT', KEYS[1], 'reserved', estimate)
    redis.call('HSET', KEYS[3], request_id, estimate)
    redis.call('ZADD', KEYS[2], now + reservation_ttl, request_id)
    redis.call('ZADD', KEYS[4], now, request_id)
    redis.call('EXPIRE', KEYS[4], 120)
    return {1, request_id}
    """

    _SETTLE_LUA = """
    local request_id = ARGV[1]
    local actual = tonumber(ARGV[2])
    local estimate = tonumber(redis.call('HGET', KEYS[3], request_id) or '')
    if not estimate then
      return 0
    end
    redis.call('HDEL', KEYS[3], request_id)
    redis.call('ZREM', KEYS[2], request_id)
    redis.call('HINCRBYFLOAT', KEYS[1], 'reserved', -estimate)
    redis.call('HINCRBYFLOAT', KEYS[1], 'spent', actual)
    return 1
    """

    def __init__(self, redis_url: str, *, prefix: str = "helpdesk:gateway-quota") -> None:
        try:
            import redis
        except ImportError as error:  # pragma: no cover - deployment misconfiguration
            raise RuntimeError("Redis quota storage requires the redis package") from error
        self._client = redis.Redis.from_url(redis_url, decode_responses=True)
        self._prefix = prefix.rstrip(":")

    def _keys(self, key: str) -> tuple[str, str, str, str]:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        base = f"{self._prefix}:{{{digest}}}"
        return f"{base}:state", f"{base}:reservation-expiry", f"{base}:reservations", f"{base}:requests"

    def ping(self) -> bool:
        return bool(self._client.ping())

    def reserve(self, key: str, estimated_cost: float, reservation_id: str | None = None) -> str:
        policy = CONFIG["keys"].get(key)
        if policy is None:
            raise HTTPException(status_code=401, detail="Unknown gateway key")
        if estimated_cost < 0:
            raise ValueError("estimated cost cannot be negative")
        reservation_id = reservation_id or uuid.uuid4().hex
        keys = self._keys(key)
        result = self._client.eval(
            self._RESERVE_LUA,
            len(keys),
            *keys,
            int(time.time() * 1000),
            reservation_id,
            int(policy["requests_per_minute"]),
            float(policy["max_budget_usd"]),
            estimated_cost,
            self.RESERVATION_TTL_MS,
        )
        if int(result[0]) == 0:
            detail = (
                "Gateway key request limit exceeded"
                if result[1] == "rate"
                else "Gateway key budget exceeded"
            )
            raise HTTPException(status_code=429, detail=detail)
        return reservation_id

    def settle(
        self,
        key: str,
        estimate: float,
        actual: float,
        reservation_id: str | None = None,
    ) -> None:
        if estimate < 0:
            raise ValueError("estimate cannot be negative")
        if actual < 0:
            raise ValueError("actual cost cannot be negative")
        # Legacy direct callers are supported, but all gateway request paths pass
        # a unique reservation id so duplicate settlements are ignored atomically.
        if reservation_id is None:
            raise ValueError("reservation_id is required for Redis quota settlement")
        keys = self._keys(key)
        self._client.eval(self._SETTLE_LUA, len(keys[:3]), *keys[:3], reservation_id, actual)


def _ledger_from_environment(environ: dict[str, str] | None = None) -> KeyLedger | RedisKeyLedger:
    settings = os.environ if environ is None else environ
    required = settings.get("REDIS_REQUIRED", "false").strip().lower() in {"1", "true", "yes"}
    redis_url = settings.get("REDIS_URL")
    if required and not redis_url:
        raise RuntimeError("REDIS_URL is required when REDIS_REQUIRED is enabled")
    if not redis_url:
        return KeyLedger()

    shared_ledger = RedisKeyLedger(redis_url)
    if required:
        try:
            available = shared_ledger.ping()
        except Exception as error:
            raise RuntimeError("Redis quota storage is unavailable") from error
        if not available:
            raise RuntimeError("Redis quota storage is unavailable")
    return shared_ledger


ledger = _ledger_from_environment()


def estimate_cost(
    content: str,
    max_output_tokens: int,
    destination_names: list[str],
    *,
    attempt_count: int = 1,
) -> float:
    # Byte-level input is deliberately conservative across tokenizer families;
    # reserve the full requested output allowance at the most expensive fallback.
    input_tokens = max(1, len(content.encode("utf-8")))
    prices = [CONFIG["models"][name] for name in destination_names]
    worst_input = max(float(item["input_usd_per_million"]) for item in prices)
    worst_output = max(float(item["output_usd_per_million"]) for item in prices)
    per_attempt = (input_tokens * worst_input + max_output_tokens * worst_output) / 1_000_000
    return per_attempt * max(1, attempt_count)


def response_cost(destination_name: str, payload: dict[str, Any], output_text: str) -> float:
    model = CONFIG["models"][destination_name]
    usage = payload.get("usage") or {}
    input_tokens = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
    output_tokens = int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0)
    if input_tokens == 0:
        input_tokens = 1
    if output_tokens == 0:
        output_tokens = max(1, len(output_text) // 4)
    return (
        input_tokens * float(model["input_usd_per_million"])
        + output_tokens * float(model["output_usd_per_million"])
    ) / 1_000_000


def provider_request(destination_name: str, request: CompletionRequest) -> tuple[dict[str, Any], str]:
    destination = CONFIG["models"][destination_name]
    provider = destination["provider"]
    text = f"TASK: {request.task}\n{request.content}"
    timeout = _upstream_timeout_seconds(request)
    if provider == "openai":
        url = f"{PROVIDER_URL}/openai/v1/chat/completions"
        headers = {"Authorization": f"Bearer {PROVIDER_KEYS[provider]}"}
        body = {
            "model": destination["model"],
            "messages": [{"role": "user", "content": text}],
            "max_tokens": request.max_output_tokens,
        }
    else:
        url = f"{PROVIDER_URL}/anthropic/v1/messages"
        headers = {
            "x-api-key": PROVIDER_KEYS[provider],
            "anthropic-version": "2023-06-01",
        }
        body = {
            "model": destination["model"],
            "max_tokens": request.max_output_tokens,
            "messages": [{"role": "user", "content": text}],
        }
    with httpx.Client(timeout=timeout) as client:
        response = client.post(url, headers=headers, json=body)
        response.raise_for_status()
        payload = response.json()
    if provider == "openai":
        output = payload["choices"][0]["message"]["content"]
    else:
        output = next(block["text"] for block in payload["content"] if block.get("type") == "text")
    return payload, output


async def provider_stream(destination_name: str, request: CompletionRequest) -> AsyncIterator[str]:
    destination = CONFIG["models"][destination_name]
    provider = destination["provider"]
    text = f"TASK: {request.task}\n{request.content}"
    if provider == "openai":
        url = f"{PROVIDER_URL}/openai/v1/chat/completions"
        headers = {"Authorization": f"Bearer {PROVIDER_KEYS[provider]}"}
        body = {
            "model": destination["model"],
            "messages": [{"role": "user", "content": text}],
            "max_tokens": request.max_output_tokens,
            "stream": True,
        }
    else:
        url = f"{PROVIDER_URL}/anthropic/v1/messages"
        headers = {
            "x-api-key": PROVIDER_KEYS[provider],
            "anthropic-version": "2023-06-01",
        }
        body = {
            "model": destination["model"],
            "max_tokens": request.max_output_tokens,
            "messages": [{"role": "user", "content": text}],
            "stream": True,
        }
    timeout = httpx.Timeout(float(CONFIG["retry"]["upstream_timeout_seconds"]), connect=1.0)
    terminal_success = False
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", url, headers=headers, json=body) as response:
            if response.status_code >= 400:
                detail = (await response.aread()).decode("utf-8", errors="replace")
                raise RuntimeError(f"Provider HTTP {response.status_code}: {detail[:300]}")
            event_name = ""
            async for line in response.aiter_lines():
                if not line:
                    event_name = ""
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if provider == "openai" and raw == "[DONE]":
                    terminal_success = True
                    break
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError as error:
                    raise RuntimeError("Provider returned malformed streaming JSON") from error
                if not isinstance(item, dict):
                    raise RuntimeError("Provider returned an invalid streaming event")
                if event_name == "error" or item.get("type") == "error" or "error" in item:
                    detail = item.get("error", item)
                    message = detail.get("message", "Provider stream failed") if isinstance(detail, dict) else str(detail)
                    raise RuntimeError(str(message))

                if provider == "openai":
                    choices = item.get("choices") or []
                    if not isinstance(choices, list):
                        raise RuntimeError("Provider returned invalid completion choices")
                    for choice in choices:
                        if not isinstance(choice, dict):
                            raise RuntimeError("Provider returned an invalid completion choice")
                        if choice.get("finish_reason") == "length":
                            raise RuntimeError("Provider stream was truncated at the output token limit")
                    delta = next(
                        (
                            choice.get("delta", {}).get("content")
                            for choice in choices
                            if isinstance(choice.get("delta"), dict)
                            and choice["delta"].get("content")
                        ),
                        None,
                    )
                else:
                    if event_name == "message_stop" or item.get("type") == "message_stop":
                        terminal_success = True
                        break
                    if item.get("type") == "message_delta":
                        stop_reason = (item.get("delta") or {}).get("stop_reason")
                        if stop_reason == "max_tokens":
                            raise RuntimeError("Provider stream was truncated at the output token limit")
                    delta_payload = item.get("delta") or {}
                    delta = delta_payload.get("text") if isinstance(delta_payload, dict) else None
                if delta:
                    yield str(delta)
    if not terminal_success:
        raise RuntimeError("Provider stream ended without an explicit success terminal")


def authorized_key(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Bearer gateway key required")
    key = authorization.removeprefix("Bearer ").strip()
    if key not in CONFIG["keys"]:
        raise HTTPException(status_code=401, detail="Unknown gateway key")
    return key


async def _stream_response(
    request: CompletionRequest,
    key: str,
    destinations: list[str],
    estimate: float,
    reservation_id: str | None = None,
):
    emitted = False
    settled = False
    attempt_active = False
    failed_attempts = 0
    attempts = int(CONFIG["retry"]["attempts_per_destination"])
    attempt_slots = max(1, attempts * len(destinations))
    attempt_estimate = estimate / attempt_slots
    backoff = float(CONFIG["retry"]["backoff_seconds"])
    deadline = time.monotonic() + float(CONFIG["retry"]["max_total_seconds"])

    def settle(actual: float) -> None:
        nonlocal settled
        if not settled:
            ledger.settle(key, estimate, actual, reservation_id)
            settled = True

    try:
        for destination_name in destinations:
            for attempt in range(attempts):
                if time.monotonic() >= deadline:
                    settle(failed_attempts * attempt_estimate)
                    yield f"event: error\ndata: {json.dumps({'message': 'Gateway total deadline exceeded'})}\n\n"
                    return
                try:
                    attempt_active = True
                    remaining = max(0.001, deadline - time.monotonic())
                    async with asyncio.timeout(remaining):
                        async for text in provider_stream(destination_name, request):
                            if time.monotonic() >= deadline:
                                settle((failed_attempts + 1) * attempt_estimate)
                                attempt_active = False
                                yield f"event: error\ndata: {json.dumps({'message': 'Gateway total deadline exceeded'})}\n\n"
                                return
                            emitted = True
                            yield f"data: {json.dumps({'text': text}, ensure_ascii=False)}\n\n"
                    attempt_active = False
                    # Streaming responses have no reliable usage payload. Charge the
                    # full per-attempt reservation rather than undercounting consumption.
                    settle((failed_attempts + 1) * attempt_estimate)
                    yield "event: end\ndata: {}\n\n"
                    return
                except Exception:  # network and provider errors share the bounded failover path
                    attempt_active = False
                    if emitted:
                        settle((failed_attempts + 1) * attempt_estimate)
                        yield f"event: error\ndata: {json.dumps({'message': 'Generation failed after streaming began'}, ensure_ascii=False)}\n\n"
                        return
                    failed_attempts += 1
                    if attempt + 1 < attempts:
                        await asyncio.sleep(backoff * (attempt + 1))
        settle(failed_attempts * attempt_estimate)
        yield f"event: error\ndata: {json.dumps({'message': 'All equivalent model destinations failed'}, ensure_ascii=False)}\n\n"
    except BaseException:
        settle((failed_attempts + int(attempt_active)) * attempt_estimate)
        raise


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield


app = FastAPI(title="Local Helpdesk AI Gateway", lifespan=lifespan)


@app.middleware("http")
async def correlate_request(request: Request, call_next):
    correlation_id = _normalized_correlation_id(request.headers.get("X-Request-ID"))
    token = _request_correlation_id.set(correlation_id)
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = correlation_id
        return response
    finally:
        _request_correlation_id.reset(token)


@app.get("/health")
def health() -> dict[str, str]:
    try:
        if not ledger.ping():
            raise RuntimeError("Quota store is unavailable")
    except Exception as error:
        logger.warning("gateway_readiness_failed error_type=%s", type(error).__name__)
        raise HTTPException(status_code=503, detail={"status": "unavailable"}) from error
    return {"status": "ok"}


@app.post("/v1/completions")
async def complete(request: CompletionRequest, authorization: str | None = Header(default=None)):
    key = authorized_key(authorization)
    destinations = CONFIG["capabilities"].get(request.capability)
    if not destinations:
        raise HTTPException(status_code=404, detail="Unknown logical capability")
    prompt = f"TASK: {request.task}\n{request.content}"
    attempts = int(CONFIG["retry"]["attempts_per_destination"])
    attempt_estimate = estimate_cost(prompt, request.max_output_tokens, destinations)
    estimate = attempt_estimate * max(1, attempts * len(destinations))
    reservation_id = uuid.uuid4().hex
    try:
        ledger.reserve(key, estimate, reservation_id)
    except HTTPException as error:
        if error.status_code == 429:
            diagnostic_code = _ADMISSION_FAILURE_CODES.get(
                str(error.detail), "admission_rejected"
            )
            logger.warning(
                "gateway_admission_rejected status_code=429 diagnostic_code=%s correlation_id=%s",
                diagnostic_code,
                _request_correlation_id.get(),
            )
        raise
    if request.stream:
        return StreamingResponse(
            _stream_response(request, key, destinations, estimate, reservation_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    backoff = float(CONFIG["retry"]["backoff_seconds"])
    total_deadline = _total_deadline_seconds(request)
    failed_attempts = 0
    attempt_active = False
    settled = False

    def settle(actual: float) -> None:
        nonlocal settled
        if not settled:
            ledger.settle(key, estimate, actual, reservation_id)
            settled = True

    try:
        async with asyncio.timeout(total_deadline):
            for destination_name in destinations:
                for attempt in range(attempts):
                    attempt_active = True
                    try:
                        payload, output = await asyncio.to_thread(provider_request, destination_name, request)
                        actual = response_cost(destination_name, payload, output)
                        attempt_active = False
                        settle(failed_attempts * attempt_estimate + actual)
                        return {"text": output, "destination": destination_name}
                    except httpx.HTTPStatusError as error:
                        attempt_active = False
                        status = error.response.status_code
                        if status < 500 and status != 429:
                            settle(failed_attempts * attempt_estimate)
                            raise HTTPException(status_code=502, detail="Gateway provider rejected the request") from error
                        failed_attempts += 1
                    except Exception:
                        attempt_active = False
                        failed_attempts += 1
                    if attempt + 1 < attempts:
                        await asyncio.sleep(backoff * (attempt + 1))
    except TimeoutError as error:
        settle((failed_attempts + int(attempt_active)) * attempt_estimate)
        raise HTTPException(status_code=503, detail="Gateway total deadline exceeded") from error
    except BaseException:
        settle((failed_attempts + int(attempt_active)) * attempt_estimate)
        raise
    settle(failed_attempts * attempt_estimate)
    raise HTTPException(status_code=503, detail={"message": "All equivalent model destinations failed"})
