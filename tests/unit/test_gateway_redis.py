from __future__ import annotations

import os
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "gateway"))

import service as gateway_service  # noqa: E402

REDIS_TEST_URL = os.environ.get("REDIS_TEST_URL")
pytestmark = pytest.mark.skipif(not REDIS_TEST_URL, reason="set REDIS_TEST_URL to run Redis integration checks")


@pytest.fixture
def ledgers(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, str, str]:
    assert REDIS_TEST_URL is not None
    prefix = f"helpdesk:test:quota:{uuid.uuid4().hex}"
    key = f"test-key-{uuid.uuid4().hex}"
    monkeypatch.setitem(
        gateway_service.CONFIG["keys"],
        key,
        {"requests_per_minute": 1, "max_budget_usd": 0.02},
    )
    first = gateway_service.RedisKeyLedger(REDIS_TEST_URL, prefix=prefix)
    second = gateway_service.RedisKeyLedger(REDIS_TEST_URL, prefix=prefix)
    try:
        yield first, second, key, prefix
    finally:
        keys = list(first._client.scan_iter(match=f"{prefix}:*"))
        if keys:
            first._client.delete(*keys)
        gateway_service.CONFIG["keys"].pop(key, None)


def test_shared_quota_is_atomic_and_duplicate_settlement_is_harmless(ledgers) -> None:
    first, second, key, _ = ledgers
    first.reserve(key, 0.01, "reservation-one")

    with pytest.raises(HTTPException) as rate_limited:
        second.reserve(key, 0.001, "reservation-two")
    assert rate_limited.value.status_code == 429
    assert "request limit" in str(rate_limited.value.detail)

    first.settle(key, 0.01, 0.006, "reservation-one")
    second.settle(key, 0.01, 0.006, "reservation-one")
    state_key = first._keys(key)[0]
    state = first._client.hgetall(state_key)
    assert float(state["spent"]) == pytest.approx(0.006)
    assert float(state["reserved"]) == pytest.approx(0.0)


def test_concurrent_instances_allow_only_one_request_in_a_shared_window(ledgers) -> None:
    first, second, key, _ = ledgers
    barrier = threading.Barrier(3)
    outcomes: list[str] = []
    lock = threading.Lock()

    def reserve(ledger: Any, reservation_id: str) -> None:
        barrier.wait()
        try:
            ledger.reserve(key, 0.001, reservation_id)
            result = "accepted"
        except HTTPException as error:
            result = "rejected" if error.status_code == 429 else f"http-{error.status_code}"
        with lock:
            outcomes.append(result)

    threads = [
        threading.Thread(target=reserve, args=(first, "concurrent-one")),
        threading.Thread(target=reserve, args=(second, "concurrent-two")),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=3)

    assert all(not thread.is_alive() for thread in threads)
    assert sorted(outcomes) == ["accepted", "rejected"]


def test_expired_reservation_is_charged_conservatively_before_new_admission(ledgers) -> None:
    first, second, key, _ = ledgers
    first.reserve(key, 0.01, "reservation-expired")
    expiry_key = first._keys(key)[1]
    first._client.zadd(expiry_key, {"reservation-expired": 1})
    request_window_key = first._keys(key)[3]
    first._client.zadd(request_window_key, {"reservation-expired": 1})

    with pytest.raises(HTTPException) as over_budget:
        second.reserve(key, 0.011, "reservation-next")
    assert over_budget.value.status_code == 429
    assert "budget exceeded" in str(over_budget.value.detail)

    state_key, _, reservations_key, _ = first._keys(key)
    state = first._client.hgetall(state_key)
    assert float(state["spent"]) == pytest.approx(0.01)
    assert float(state["reserved"]) == pytest.approx(0.0)
    assert first._client.hget(reservations_key, "reservation-expired") is None
