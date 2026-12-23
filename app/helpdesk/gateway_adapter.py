from __future__ import annotations

import json
from typing import AsyncIterator

import httpx

from .config import load_gateway_config
from .ports import GatewayFailure


class GatewayAdapter:
    """The only application component that speaks the gateway HTTP protocol."""

    def __init__(self, base_url: str | None = None, api_key: str | None = None) -> None:
        settings = load_gateway_config() if base_url is None or api_key is None else None
        self.base_url = (base_url if base_url is not None else settings.gateway_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.gateway_api_key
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
        try:
            with httpx.Client(timeout=httpx.Timeout(26.0, connect=1.0)) as client:
                response = client.post(
                    f"{self.base_url}/v1/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=request,
                )
                response.raise_for_status()
                return str(response.json()["text"])
        except httpx.TimeoutException as error:
            raise GatewayFailure("AI gateway timed out before the 26-second request deadline", 503) from error
        except httpx.HTTPStatusError as error:
            detail = error.response.text[:500]
            raise GatewayFailure(f"AI gateway HTTP {error.response.status_code}: {detail}", error.response.status_code) from error
        except (httpx.HTTPError, ValueError, KeyError) as error:
            raise GatewayFailure(f"AI gateway response unavailable: {error}", 503) from error

    async def stream(self, capability: str, task: str, content: str, *, max_output_tokens: int = 2000) -> AsyncIterator[str]:
        request = {
            "capability": capability,
            "task": task,
            "content": content,
            "max_output_tokens": max_output_tokens,
            "stream": True,
        }
        event_name = ""
        saw_end = False
        timeout = httpx.Timeout(13.0, connect=1.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/v1/completions",
                    headers={"Authorization": f"Bearer {self.api_key}", "Accept": "text/event-stream"},
                    json=request,
                ) as response:
                    if response.status_code >= 400:
                        detail = (await response.aread()).decode("utf-8", errors="replace")[:500]
                        raise GatewayFailure(f"AI gateway HTTP {response.status_code}: {detail}", response.status_code)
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
                            raise GatewayFailure("Malformed stream event from AI gateway", 502) from error
                        if event_name == "error":
                            raise GatewayFailure(str(payload.get("message", "Streaming generation failed")), 503)
                        if event_name == "end":
                            saw_end = True
                            break
                        text = payload.get("text")
                        if text:
                            yield str(text)
                    if not saw_end:
                        raise GatewayFailure("AI gateway stream ended without a terminal event", 502)
        except httpx.TimeoutException as error:
            raise GatewayFailure("AI gateway stream timed out", 503) from error
        except httpx.HTTPError as error:
            raise GatewayFailure(f"AI gateway stream unavailable: {error}", 503) from error
