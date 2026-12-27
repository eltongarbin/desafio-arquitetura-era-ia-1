import shutil
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import pilot_validation
from scripts.pilot_validation import criterion_status, failed_criteria, summarize_criteria


def test_criterion_status_distinguishes_not_applicable_from_pass() -> None:
    assert criterion_status(True) == "pass"
    assert criterion_status(False) == "fail"
    assert criterion_status(None) == "not_applicable"


def test_criteria_summary_counts_not_applicable_separately() -> None:
    report = {
        "results": {
            "admission": {
                "cases": [
                    {
                        "criteria": {
                            "job_failed": "pass",
                            "budget_rejection_prevented_provider_calls": "not_applicable",
                            "public_reason_sanitized": "fail",
                        }
                    }
                ]
            }
        }
    }

    assert summarize_criteria(report) == {"pass": 1, "fail": 1, "not_applicable": 1}
    assert failed_criteria(report) == [
        "results.admission.cases[0].criteria.public_reason_sanitized"
    ]


def test_legacy_boolean_criteria_remain_readable() -> None:
    report = {"criteria": {"observed": True, "failed": False, "not_run": None}}

    assert summarize_criteria(report) == {"pass": 1, "fail": 1, "not_applicable": 1}
    assert failed_criteria(report) == ["criteria.failed"]


def test_configure_compose_keeps_second_gateway_under_services_and_uses_redis(
    tmp_path: Path, monkeypatch
) -> None:
    root = Path(__file__).resolve().parents[2]
    shutil.copyfile(root / "compose.yaml", tmp_path / "compose.yaml")
    allocated = iter((18090, 18000, 18081, 18082))
    monkeypatch.setattr(pilot_validation, "free_port", lambda: next(allocated))

    ports = pilot_validation.configure_compose(tmp_path, add_gateway2=True)
    compose_text = (tmp_path / "compose.yaml").read_text(encoding="utf-8")
    services, _ = compose_text.split("\nvolumes:\n", maxsplit=1)
    gateway2 = services.split("\n  gateway2:\n", maxsplit=1)[1]

    assert ports == {"fake": 18090, "edge": 18000, "gateway": 18081, "gateway2": 18082}
    assert compose_text.index("  gateway2:") < compose_text.index("\nvolumes:\n")
    assert f'127.0.0.1:{ports["gateway2"]}:8081' in gateway2
    assert "REDIS_URL: redis://redis:6379/0" in gateway2
    assert 'REDIS_REQUIRED: "true"' in gateway2
    assert "./gateway/config.yaml:/srv/config.yaml:ro" in gateway2
    assert "provider-fake:\n        condition: service_healthy" in gateway2
    assert "redis:\n        condition: service_healthy" in gateway2


def test_f1_sync_healthcheck_override_applies_only_to_isolated_compose(
    tmp_path: Path,
) -> None:
    source = Path(__file__).resolve().parents[2] / "compose.yaml"
    original_text = source.read_text(encoding="utf-8")
    isolated_compose = tmp_path / "compose.yaml"
    shutil.copyfile(source, isolated_compose)

    pilot_validation.configure_f1_sync_healthcheck(tmp_path)

    assert source.read_text(encoding="utf-8") == original_text
    configured = isolated_compose.read_text(encoding="utf-8")
    assert "http://127.0.0.1:8080/health" in configured
    assert "http://127.0.0.1:8080/ready" not in configured


def test_http_json_can_observe_redirect_without_following_it() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/status":
                self.send_response(303)
                self.send_header("Location", "/result")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ready": true}')

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        followed_status, followed_body, _ = pilot_validation.http_json(base_url + "/status")
        raw_status, raw_body, raw_headers = pilot_validation.http_json(
            base_url + "/status", follow_redirects=False
        )
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()

    assert followed_status == 200
    assert followed_body == {"ready": True}
    assert raw_status == 303
    assert raw_body is None
    assert raw_headers["location"] == "/result"


def test_compose_stack_inspects_named_volume_and_healthy_state(
    tmp_path: Path, monkeypatch
) -> None:
    stack = pilot_validation.ComposeStack(tmp_path, ports={})
    monkeypatch.setattr(
        stack,
        "cmd",
        lambda *args, **kwargs: SimpleNamespace(stdout=b"container-id\n"),
    )
    outputs = iter((
        b'[{"Type":"bind","Destination":"/config"},'
        b'{"Type":"volume","Destination":"/data","Name":"pilot_redis-data"}]',
        b'{"Status":"running","Health":{"Status":"healthy"}}',
    ))
    monkeypatch.setattr(
        pilot_validation.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=next(outputs), stderr=b"",
        ),
    )

    assert stack.named_volume("redis", "/data") == "pilot_redis-data"
    assert pilot_validation.wait_compose_healthy(stack, "report-worker") == {
        "status": "running",
        "health": "healthy",
    }


def test_observe_pending_report_requires_http_200_and_pending_state(monkeypatch) -> None:
    monkeypatch.setattr(
        pilot_validation,
        "http_json",
        lambda *args, **kwargs: (200, {"state": "pending"}, {}),
    )

    assert pilot_validation.observe_pending_report("http://edge/status/job-1") == {
        "http_status": 200,
        "state": "pending",
    }


def test_observe_pending_report_rejects_a_job_already_running(monkeypatch) -> None:
    monkeypatch.setattr(
        pilot_validation,
        "http_json",
        lambda *args, **kwargs: (200, {"state": "running"}, {}),
    )

    try:
        pilot_validation.observe_pending_report("http://edge/status/job-1")
    except RuntimeError as error:
        assert "state=pending" in str(error)
    else:
        raise AssertionError("a running job must not satisfy the pre-restart pending check")


def test_poll_report_completion_observes_pending_then_terminal_redirect(monkeypatch) -> None:
    responses = iter((
        (200, {"state": "pending"}, {}),
        (303, None, {"location": "/reports/topics/job-1"}),
    ))
    monkeypatch.setattr(
        pilot_validation,
        "http_json",
        lambda *args, **kwargs: next(responses),
    )
    monkeypatch.setattr(pilot_validation.time, "sleep", lambda _: None)

    assert pilot_validation.poll_report_completion(
        "http://edge/status/job-1", timeout=1,
    ) == {
        "terminal_http_status": 303,
        "terminal_location": "/reports/topics/job-1",
        "terminal_state": "completed",
        "pending_http_200_observed": True,
        "failure_reason_sanitized": False,
    }


def test_poll_report_completion_marks_only_the_public_failure_reason_sanitized(monkeypatch) -> None:
    monkeypatch.setattr(
        pilot_validation,
        "http_json",
        lambda *args, **kwargs: (
            200,
            {"state": "failed", "reason": pilot_validation.PUBLIC_REPORT_FAILURE},
            {},
        ),
    )

    assert pilot_validation.poll_report_completion(
        "http://edge/status/job-1", timeout=1,
    ) == {
        "terminal_http_status": None,
        "terminal_location": None,
        "terminal_state": "failed",
        "pending_http_200_observed": False,
        "failure_reason_sanitized": True,
    }


def test_poll_report_completion_rejects_a_missing_job(monkeypatch) -> None:
    monkeypatch.setattr(
        pilot_validation,
        "http_json",
        lambda *args, **kwargs: (404, None, {}),
    )

    try:
        pilot_validation.poll_report_completion(
            "http://edge/status/job-1", timeout=1,
        )
    except RuntimeError as error:
        assert "disappeared" in str(error)
    else:
        raise AssertionError("a missing report must not be treated as completed")


def test_safe_log_event_filters_worker_diagnostics_to_requested_job() -> None:
    job_id = "job-1"
    expected_line = (
        "report_job_failed job_id=job-1 status_code=429 "
        "diagnostic_code=admission_budget_limit correlation_id=" + "a" * 32
    )
    other_job_line = (
        "report_job_failed job_id=job-2 status_code=500 "
        "diagnostic_code=gateway_failure correlation_id=" + "b" * 32
    )
    lines = [expected_line, other_job_line]
    stack = SimpleNamespace(
        logs_matching=lambda service, expression: [
            line for line in lines if expression.search(line)
        ]
    )

    assert pilot_validation.safe_log_event(
        stack, "report-worker", "worker", job_id=job_id,
    ) == [{
        "status_code": "429",
        "diagnostic_code": "admission_budget_limit",
        "correlation_id": "a" * 32,
    }]
