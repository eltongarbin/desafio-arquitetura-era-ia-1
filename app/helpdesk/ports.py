from __future__ import annotations

from typing import AsyncIterator, Protocol


class InferencePort(Protocol):
    """Synchronous logical-capability interface used by application features."""

    def complete(self, capability: str, task: str, content: str, *, max_output_tokens: int = 2000) -> str: ...


class StreamingInferencePort(InferencePort, Protocol):
    """Optional streaming capability used by negotiated reply generation."""

    def stream(self, capability: str, task: str, content: str, *, max_output_tokens: int = 2000) -> AsyncIterator[str]: ...


class GatewayFailure(RuntimeError):
    """Stable application-facing error contract for unavailable model inference."""

    def __init__(
        self,
        message: str,
        status_code: int = 503,
        *,
        diagnostic_code: str = "gateway_failure",
        correlation_id: str = "unavailable",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.diagnostic_code = diagnostic_code
        self.correlation_id = correlation_id


class InvalidInferenceOutput(ValueError):
    """Model output did not satisfy a feature's application contract."""
