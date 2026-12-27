from __future__ import annotations

import sys
import threading
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "app"))

from helpdesk import report  # noqa: E402
from helpdesk.ports import GatewayFailure  # noqa: E402


def test_report_stops_scheduling_batches_after_observing_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    tickets = [
        {"id": f"TK-{index:04}", "text": "synthetic ticket"}
        for index in range(report.BATCH_SIZE * 20)
    ]
    monkeypatch.setattr(report, "_tickets_in_period", lambda *_: tickets)
    all_initial_batches_started = threading.Event()
    first_batch_failed = threading.Event()
    release_other_batches = threading.Event()
    lock = threading.Lock()
    calls = 0

    class Inference:
        def complete(self, capability: str, task: str, content: str, **_: Any) -> str:
            nonlocal calls
            with lock:
                calls += 1
                current = calls
                if current == report.MAX_PARALLEL_BATCHES:
                    all_initial_batches_started.set()

            if "[TK-0000]" in content:
                assert all_initial_batches_started.wait(timeout=2)
                first_batch_failed.set()
                raise GatewayFailure("synthetic upstream failure", 503)

            release_other_batches.wait(timeout=3)
            return '{"topics":[]}'

    inference = Inference()
    error: list[BaseException] = []
    progress_updates: list[tuple[int, int]] = []
    period = SimpleNamespace(start=date(2026, 8, 1), end=date(2026, 8, 31))

    def run_report() -> None:
        try:
            report.topics(
                period.start,
                period.end,
                inference=inference,
                progress=lambda completed, total: progress_updates.append((completed, total)),
            )
        except BaseException as caught:
            error.append(caught)

    thread = threading.Thread(target=run_report, daemon=True)
    thread.start()
    assert first_batch_failed.wait(timeout=3)
    # Keep the other original workers occupied long enough for the coordinator to
    # observe the failure before any replacement batch could be submitted.
    time.sleep(0.1)
    release_other_batches.set()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert len(error) == 1 and isinstance(error[0], GatewayFailure)
    assert calls == report.MAX_PARALLEL_BATCHES
    assert progress_updates == [(0, 20)]
