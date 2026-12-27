import json

from .ports import InferencePort, InvalidInferenceOutput

CATEGORIES = {"delivery", "payment", "exchange_return", "product_defect", "other"}
PRIORITIES = {"low", "medium", "high"}


def classify(
    ticket_id: str,
    text: str,
    *,
    inference: InferencePort,
) -> dict[str, str]:
    response = inference.complete("ticket.classify", "classify", text)
    try:
        data = json.loads(response)
    except json.JSONDecodeError as error:
        raise InvalidInferenceOutput("Resposta de classificação não é JSON válido") from error
    if not isinstance(data, dict):
        raise InvalidInferenceOutput("Resposta de classificação deve ser um objeto JSON")
    if data.get("category") not in CATEGORIES or data.get("priority") not in PRIORITIES:
        raise InvalidInferenceOutput("Classificação fora dos valores permitidos")
    return {"ticket_id": ticket_id, "category": data["category"], "priority": data["priority"]}
