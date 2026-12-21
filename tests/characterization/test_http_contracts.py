"""HTTP characterization snapshot for the coupled v1 and gateway v2 milestones.

These tests intentionally exercise only the public edge URL. Keep this file
unchanged through the v2-decoupled gate; final-contract tests live separately.
"""

from __future__ import annotations

import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen


BASE_URL = os.environ.get("HELPDESK_BASE_URL", "http://localhost:8000").rstrip("/")


def post_json(path: str, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
    request = Request(
        f"{BASE_URL}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=60) as response:
            status = response.status
            body = response.read()
    except HTTPError as error:
        status = error.code
        body = error.read()
    return status, json.loads(body)


def test_classification_success_contract() -> None:
    status, body = post_json(
        "/tickets/classification",
        {
            "ticket_id": "characterization-classification",
            "text": "Meu pedido nº 123456 chegou danificado. Vou abrir uma reclamação no Procon.",
        },
    )

    assert status == 200
    assert body == {
        "ticket_id": "characterization-classification",
        "category": "product_defect",
        "priority": "high",
    }


def test_suggestion_success_contract() -> None:
    status, body = post_json(
        "/tickets/reply-suggestion",
        {
            "ticket_id": "characterization-suggestion",
            "text": "Meu pedido chegou danificado e vou abrir uma reclamação no Procon.",
        },
    )

    assert status == 200
    assert body["ticket_id"] == "characterization-suggestion"
    suggestion = body["suggestion"]
    assert isinstance(suggestion, str)
    assert suggestion.startswith("Olá! Lamento muito que o produto tenha apresentado problema.")
    assert suggestion.endswith("Fico à disposição para qualquer outra dúvida. Um abraço, equipe de atendimento.")


def test_extraction_success_contract() -> None:
    status, body = post_json(
        "/tickets/extraction",
        {
            "ticket_id": "characterization-extraction",
            "text": (
                "Tenho aqui a nota fiscal 654321. Meu pedido nº 123456 veio com "
                "fone de ouvido bluetooth danificado."
            ),
        },
    )

    assert status == 200
    assert body == {
        "ticket_id": "characterization-extraction",
        "order_number": "#123456",
        "product": "fone de ouvido bluetooth",
    }


def test_report_success_contract() -> None:
    status, body = post_json(
        "/reports/topics",
        {"start": "2026-08-01", "end": "2026-08-01"},
    )

    assert status == 200
    assert body["start"] == "2026-08-01"
    assert body["end"] == "2026-08-01"
    assert body["total_tickets"] == 137
    assert isinstance(body["topics"], list)
    assert len(body["topics"]) == 15
    assert body["topics"][0] == {
        "topic": "Problema no rastreio",
        "count": 20,
        "examples": ["TK-00001", "TK-00007", "TK-00008"],
    }


INVALID_REQUESTS = [
    ("classification", "/tickets/classification", {"ticket_id": "invalid"}),
    ("suggestion", "/tickets/reply-suggestion", {"ticket_id": "invalid"}),
    ("extraction", "/tickets/extraction", {"ticket_id": "invalid"}),
    ("report", "/reports/topics", {"start": "2026-08-01"}),
]


import pytest


@pytest.mark.parametrize(("feature", "path", "payload"), INVALID_REQUESTS)
def test_invalid_request_is_rejected(
    feature: str, path: str, payload: dict[str, object]
) -> None:
    status, body = post_json(path, payload)

    assert status == 422, f"{feature} should reject a request missing required fields: {body}"
    assert isinstance(body.get("detail"), list)
