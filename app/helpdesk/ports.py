from __future__ import annotations

from typing import AsyncIterator, Protocol


class InferencePort(Protocol):
    """Application boundary for logical model capabilities."""

    def complete(self, capability: str, task: str, content: str, *, max_output_tokens: int = 2000) -> str: ...

    def stream(self, capability: str, task: str, content: str, *, max_output_tokens: int = 2000) -> AsyncIterator[str]: ...


class GatewayFailure(RuntimeError):
    """Stable application-facing error contract for unavailable model inference."""

    def __init__(self, message: str, status_code: int = 503) -> None:
        super().__init__(message)
        self.status_code = status_code


_inference: InferencePort | None = None


def bind_inference(port: InferencePort) -> None:
    global _inference
    _inference = port


def get_inference() -> InferencePort:
    if _inference is None:
        raise RuntimeError("Inference port has not been configured by the application composition root")
    return _inference
