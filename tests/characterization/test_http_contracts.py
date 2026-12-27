"""HTTP characterization of the current public edge contract.

These tests intentionally exercise only the public edge URL. F1/F2/F4 retain
synchronous response snapshots; F3 now accepts an asynchronous report job and
checks that polling eventually returns the characterized report payload.
Detailed job-state transition coverage lives in the unit contract tests.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


BASE_URL = os.environ.get("HELPDESK_BASE_URL", "http://localhost:8000").rstrip("/")
EXPECTED_RESPONSES: dict[str, dict[str, object]] = json.loads(
    Path(__file__).with_name("expected_http_responses.json").read_text(encoding="utf-8")
)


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


def get_json(path: str) -> tuple[int, dict[str, object]]:
    request = Request(f"{BASE_URL}{path}", method="GET")
    try:
        with urlopen(request, timeout=10) as response:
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
    assert body == EXPECTED_RESPONSES["suggestion"]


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


def test_report_async_success_contract() -> None:
    status, accepted = post_json(
        "/reports/topics",
        {"start": "2026-08-01", "end": "2026-08-01"},
    )

    assert status == 202
    assert set(accepted) == {"job_id", "state", "status_url"}
    assert accepted["state"] == "pending"
    status_url = accepted["status_url"]
    assert isinstance(status_url, str)
    assert status_url == f"/reports/topics/status/{accepted['job_id']}"

    deadline = time.monotonic() + 60
    while True:
        status, body = get_json(status_url)
        assert status == 200
        if "topics" in body:
            break
        assert body.get("state") in {"pending", "running"}, body
        assert time.monotonic() < deadline, f"Report job did not complete: {body}"
        time.sleep(1)

    assert body == EXPECTED_RESPONSES["report"]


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
