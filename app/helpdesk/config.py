from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Protocol


class GatewayConfigPort(Protocol):
    gateway_url: str
    gateway_api_key: str


@dataclass(frozen=True)
class GatewayConfig:
    gateway_url: str
    gateway_api_key: str


def load_gateway_config() -> GatewayConfig:
    """Only app-to-gateway configuration belongs in the application."""
    key = os.getenv("AI_GATEWAY_API_KEY", "")
    if not key:
        raise RuntimeError("AI_GATEWAY_API_KEY is required")
    return GatewayConfig(
        gateway_url=os.getenv("AI_GATEWAY_URL", "http://gateway:8081").rstrip("/"),
        gateway_api_key=key,
    )
