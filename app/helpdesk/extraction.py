import json
import re

from fastapi import HTTPException

from .ports import GatewayFailure, get_inference
from .schemas import OrderData, TicketInput

ORDER_FORMAT = re.compile(r"^#\d{6}$")


def extract(ticket: TicketInput) -> OrderData:
    try:
        text = get_inference().complete("ticket.extract", "extract", ticket.text)
    except GatewayFailure as error:
        # Extraction feeds automation: no unproven, lower-quality fallback is accepted.
        raise HTTPException(status_code=503, detail=f"Extraction unavailable; no unsafe fallback used: {error}") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise HTTPException(status_code=502, detail="Resposta de extração não é JSON válido") from error
    order_number = data.get("order_number")
    if order_number is not None and (not isinstance(order_number, str) or not ORDER_FORMAT.match(order_number)):
        raise HTTPException(status_code=502, detail="Número de pedido em formato inválido")
    product = data.get("product")
    if product is not None and not isinstance(product, str):
        raise HTTPException(status_code=502, detail="Produto extraído em formato inválido")
    return OrderData(ticket_id=ticket.ticket_id, order_number=order_number, product=product)
