from __future__ import annotations

from typing import AsyncIterator

from .ports import InferencePort


def suggest(
    ticket_id: str,
    text: str,
    *,
    inference: InferencePort,
) -> dict[str, str]:
    """Legacy JSON path used by clients that do not negotiate SSE."""
    suggestion = inference.complete("ticket.suggest", "suggest", text)
    return {"ticket_id": ticket_id, "suggestion": suggestion}


async def stream(text: str, *, inference: InferencePort) -> AsyncIterator[str]:
    """Yield generated text chunks without prescribing a transport encoding."""
    async for chunk in inference.stream("ticket.suggest", "suggest", text):
        yield chunk
