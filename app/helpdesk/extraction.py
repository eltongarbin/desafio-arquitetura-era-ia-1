from __future__ import annotations

import json
import re

from .ports import InferencePort, InvalidInferenceOutput

ORDER_FORMAT = re.compile(r"^#\d{6}$")


def extract(
    ticket_id: str,
    text: str,
    *,
    inference: InferencePort,
) -> dict[str, str | None]:
    # Extraction feeds automation: the gateway's failure policy must not be
    # replaced by a lower-quality feature-level fallback.
    response = inference.complete("ticket.extract", "extract", text)
    try:
        data = json.loads(response)
    except json.JSONDecodeError as error:
        raise InvalidInferenceOutput("Resposta de extração não é JSON válido") from error
    if not isinstance(data, dict):
        raise InvalidInferenceOutput("Resposta de extração deve ser um objeto JSON")
    order_number = data.get("order_number")
    if order_number is not None and (not isinstance(order_number, str) or not ORDER_FORMAT.match(order_number)):
        raise InvalidInferenceOutput("Número de pedido em formato inválido")
    product = data.get("product")
    if product is not None and not isinstance(product, str):
        raise InvalidInferenceOutput("Produto extraído em formato inválido")
    return {"ticket_id": ticket_id, "order_number": order_number, "product": product}
