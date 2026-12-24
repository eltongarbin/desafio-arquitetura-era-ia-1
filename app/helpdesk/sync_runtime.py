"""Synchronous gateway-backed runtime used by the v2-decoupled milestone.

The final runtime (``helpdesk.asgi:app``) deliberately evolves F2/F3 after
v2. This module binds the same gateway port while retaining all four legacy
synchronous JSON routes for the characterization gate.
"""

from .config import load_gateway_config
from .gateway_adapter import GatewayAdapter
from .ports import bind_inference

_gateway_config = load_gateway_config()
bind_inference(GatewayAdapter(_gateway_config.gateway_url, _gateway_config.gateway_api_key))

from .main import app  # noqa: E402  (compose only after the port is bound)

__all__ = ["app"]
