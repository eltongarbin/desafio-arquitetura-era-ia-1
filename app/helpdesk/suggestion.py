from __future__ import annotations

import json
from typing import AsyncIterator

from fastapi import HTTPException

from .ports import GatewayFailure, get_inference
from .schemas import ReplySuggestion, TicketInput


def suggest(ticket: TicketInput) -> ReplySuggestion:
    """Legacy JSON path used by clients that do not negotiate SSE."""
    try:
        text = get_inference().complete("ticket.suggest", "suggest", ticket.text)
    except GatewayFailure as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return ReplySuggestion(ticket_id=ticket.ticket_id, suggestion=text)


async def stream(ticket: TicketInput) -> AsyncIterator[bytes]:
    """Yield the suggestion as SSE; post-start failures stay on the event stream."""
    try:
        async for text in get_inference().stream("ticket.suggest", "suggest", ticket.text):
            data = json.dumps({"chunk": text}, ensure_ascii=False)
            yield f"data: {data}\n\n".encode("utf-8")
        event = json.dumps({"ticket_id": ticket.ticket_id}, ensure_ascii=False)
        yield f"event: end\ndata: {event}\n\n".encode("utf-8")
    except GatewayFailure:
        event = json.dumps(
            {"ticket_id": ticket.ticket_id, "message": "A geração foi interrompida"},
            ensure_ascii=False,
        )
        yield f"event: error\ndata: {event}\n\n".encode("utf-8")
