import json

from fastapi import HTTPException

from .ports import GatewayFailure, get_inference
from .schemas import Classification, TicketInput

CATEGORIES = {"delivery", "payment", "exchange_return", "product_defect", "other"}
PRIORITIES = {"low", "medium", "high"}


def classify(ticket: TicketInput) -> Classification:
    try:
        text = get_inference().complete("ticket.classify", "classify", ticket.text)
    except GatewayFailure as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise HTTPException(status_code=502, detail="Resposta de classificação não é JSON válido") from error
    if data.get("category") not in CATEGORIES or data.get("priority") not in PRIORITIES:
        raise HTTPException(status_code=502, detail="Classificação fora dos valores permitidos")
    return Classification(ticket_id=ticket.ticket_id, **data)
