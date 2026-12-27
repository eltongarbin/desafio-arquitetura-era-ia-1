from __future__ import annotations

import json
import uuid
from typing import AsyncIterator

import httpx

from .config import GatewayConfigPort, load_gateway_config
from .ports import GatewayFailure


def _validated_correlation_id(headers: httpx.Headers, fallback: str) -> str:
    """Normalize a gateway UUID header, or keep our generated request ID."""
    try:
        return uuid.UUID(headers.get("X-Request-ID", "")).hex
    except (ValueError, AttributeError, TypeError):
        return fallback


class GatewayAdapter:
    """The only application component that speaks the gateway HTTP protocol."""

    def __init__(self, config: GatewayConfigPort | None = None) -> None:
        settings = config if config is not None else load_gateway_config()
        self.base_url = settings.gateway_url.rstrip("/")
        self.api_key = settings.gateway_api_key
        if not self.api_key:
            raise RuntimeError("AI_GATEWAY_API_KEY is required")

    def complete(self, capability: str, task: str, content: str, *, max_output_tokens: int = 2000) -> str:
        request = {
            "capability": capability,
            "task": task,
            "content": content,
            "max_output_tokens": max_output_tokens,
            "stream": False,
        }
        correlation_id = uuid.uuid4().hex
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "X-Request-ID": correlation_id,
        }
        try:
            with httpx.Client(timeout=httpx.Timeout(26.0, connect=1.0)) as client:
                response = client.post(
                    f"{self.base_url}/v1/completions",
                    headers=headers,
                    json=request,
                )
                response.raise_for_status()
                return str(response.json()["text"])
        except httpx.TimeoutException as error:
            raise GatewayFailure(
                "AI gateway timed out before the 26-second request deadline",
                503,
                diagnostic_code="gateway_timeout",
                correlation_id=correlation_id,
            ) from error
        except httpx.HTTPStatusError as error:
            status_code = error.response.status_code
            response_correlation_id = _validated_correlation_id(error.response.headers, correlation_id)
            diagnostic_code = "gateway_http_error"
            if status_code == 429:
                try:
                    response_detail = error.response.json().get("detail")
                except (ValueError, AttributeError):
                    response_detail = None
                diagnostic_code = {
                    "Gateway key request limit exceeded": "admission_request_limit",
                    "Gateway key budget exceeded": "admission_budget_limit",
                }.get(str(response_detail), "admission_rejected")
            raise GatewayFailure(
                f"AI gateway returned HTTP status {status_code}",
                status_code,
                diagnostic_code=diagnostic_code,
                correlation_id=response_correlation_id,
            ) from error
        except (httpx.HTTPError, ValueError, KeyError) as error:
            raise GatewayFailure(
                "AI gateway response unavailable",
                503,
                diagnostic_code="gateway_transport_failure",
                correlation_id=correlation_id,
            ) from error

    async def stream(self, capability: str, task: str, content: str, *, max_output_tokens: int = 2000) -> AsyncIterator[str]:
        request = {
            "capability": capability,
            "task": task,
            "content": content,
            "max_output_tokens": max_output_tokens,
            "stream": True,
        }
        correlation_id = uuid.uuid4().hex
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "text/event-stream",
            "X-Request-ID": correlation_id,
        }
        event_name = ""
        saw_end = False
        timeout = httpx.Timeout(13.0, connect=1.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/v1/completions",
                    headers=headers,
                    json=request,
                ) as response:
                    correlation_id = _validated_correlation_id(response.headers, correlation_id)
                    if response.status_code >= 400:
                        raise GatewayFailure(
                            f"AI gateway returned HTTP status {response.status_code}",
                            response.status_code,
                            diagnostic_code="gateway_http_error",
                            correlation_id=correlation_id,
                        )
                    async for line in response.aiter_lines():
                        if not line:
                            event_name = ""
                            continue
                        if line.startswith("event:"):
                            event_name = line[6:].strip()
                            continue
                        if not line.startswith("data:"):
                            continue
                        try:
                            payload = json.loads(line[5:].strip())
                        except json.JSONDecodeError as error:
                            raise GatewayFailure(
                                "Malformed stream event from AI gateway",
                                502,
                                diagnostic_code="gateway_stream_malformed",
                                correlation_id=correlation_id,
                            ) from error
                        if not isinstance(payload, dict):
                            raise GatewayFailure(
                                "Malformed stream event from AI gateway",
                                502,
                                diagnostic_code="gateway_stream_malformed",
                                correlation_id=correlation_id,
                            )
                        if event_name == "error":
                            raise GatewayFailure(
                                "AI gateway streaming request failed",
                                503,
                                diagnostic_code="gateway_stream_error",
                                correlation_id=correlation_id,
                            )
                        if event_name == "end":
                            saw_end = True
                            break
                        text = payload.get("text")
                        if text is not None and not isinstance(text, str):
                            raise GatewayFailure(
                                "Malformed stream text from AI gateway",
                                502,
                                diagnostic_code="gateway_stream_malformed",
                                correlation_id=correlation_id,
                            )
                        if text:
                            yield text
                    if not saw_end:
                        raise GatewayFailure(
                            "AI gateway stream ended without a terminal event",
                            502,
                            diagnostic_code="gateway_stream_incomplete",
                            correlation_id=correlation_id,
                        )
        except httpx.TimeoutException as error:
            raise GatewayFailure(
                "AI gateway stream timed out",
                503,
                diagnostic_code="gateway_timeout",
                correlation_id=correlation_id,
            ) from error
        except httpx.HTTPError as error:
            raise GatewayFailure(
                "AI gateway stream unavailable",
                503,
                diagnostic_code="gateway_transport_failure",
                correlation_id=correlation_id,
            ) from error
