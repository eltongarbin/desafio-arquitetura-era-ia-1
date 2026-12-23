"""Provider-neutral helpers retained for older application imports."""

from __future__ import annotations

import json

from .ports import get_inference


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
