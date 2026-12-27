"""Provider-neutral legacy facade over the configured inference port."""

from __future__ import annotations

import json

from .ports import InferencePort

_inference: InferencePort | None = None


def bind_inference(port: InferencePort) -> None:
    """Bind the process-local compatibility facade from an application root."""
    global _inference
    _inference = port


def get_inference() -> InferencePort:
    if _inference is None:
        raise RuntimeError("Inference port has not been configured by the application composition root")
    return _inference


def complete(capability: str, task: str, content: str, *, max_output_tokens: int = 2000) -> str:
    """Resolve a logical capability through the configured inference port."""
    return get_inference().complete(
        capability,
        task,
        content,
        max_output_tokens=max_output_tokens,
    )


def parse_json(text: str) -> dict:
    return json.loads(text)
