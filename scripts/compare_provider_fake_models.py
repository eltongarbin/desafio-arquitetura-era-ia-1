#!/usr/bin/env python3
"""Compare configured large/mini fake models on fixed, synthetic feature inputs.

Run only against an isolated, disposable provider-fake instance. This script
resets its in-memory admin state before making eight inference calls.
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any


CASES = (
    {
        "feature": "F1",
        "capability": "ticket.classify",
        "task": "classify",
        "provider": "openai",
        "input": "Meu pedido #481516 não chegou e fui cobrado duas vezes. É urgente.",
    },
    {
        "feature": "F2",
        "capability": "ticket.suggest",
        "task": "suggest",
        "provider": "anthropic",
        "input": "Meu pedido #481516 não chegou e preciso de uma solução.",
    },
    {
        "feature": "F3",
        "capability": "report.topics",
        "task": "topics",
        "provider": "anthropic",
        "input": (
            "[TK-00001] Meu pedido não chegou no prazo\n"
            "[TK-00002] O rastreio do pedido está parado\n"
            "[TK-00003] Fui cobrado duas vezes no cartão\n"
            "[TK-00004] O produto chegou quebrado\n"
            "[TK-00005] Quero trocar o tamanho do tênis\n"
            "[TK-00006] Não reconheço o pagamento via pix"
        ),
    },
    {
        "feature": "F4",
        "capability": "ticket.extract",
        "task": "extract",
        "provider": "openai",
        "input": (
            "A nota fiscal 123456 é do pedido #605065, que contém "
            "fone de ouvido bluetooth."
        ),
    },
)

MODELS = {
    ("openai", "large"): "gpt-fake-large",
    ("openai", "mini"): "gpt-fake-mini",
    ("anthropic", "large"): "claude-fake-large",
    ("anthropic", "mini"): "claude-fake-mini",
}


def request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 90,
) -> tuple[int, dict[str, Any]]:
    payload = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers=headers or {},
        method=method,
    )
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        raw = response.read()
        decoded = json.loads(raw) if raw else {}
        return response.status, decoded


def infer(base_url: str, case: dict[str, str], size: str) -> dict[str, Any]:
    provider = case["provider"]
    model = MODELS[(provider, size)]
    user_content = f"TASK: {case['task']}\n{case['input']}"

    if provider == "openai":
        status, response = request_json(
            f"{base_url}/openai/v1/chat/completions",
            method="POST",
            headers={
                "Authorization": "Bearer sk-fake-openai-0001",
                "Content-Type": "application/json",
            },
            body={"model": model, "messages": [{"role": "user", "content": user_content}]},
        )
        if status != 200:
            raise RuntimeError(f"{case['feature']} {model}: provider returned HTTP {status}")
        output = response["choices"][0]["message"]["content"]
        usage = response.get("usage", {})
        finish_reason = response["choices"][0].get("finish_reason")
    else:
        status, response = request_json(
            f"{base_url}/anthropic/v1/messages",
            method="POST",
            headers={
                "x-api-key": "sk-ant-fake-0001",
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            body={
                "model": model,
                "max_tokens": 2000,
                "messages": [{"role": "user", "content": user_content}],
            },
        )
        if status != 200:
            raise RuntimeError(f"{case['feature']} {model}: provider returned HTTP {status}")
        output = "".join(
            block.get("text", "") for block in response.get("content", [])
            if block.get("type") == "text"
        )
        usage = response.get("usage", {})
        finish_reason = response.get("stop_reason")

    return {
        "model": model,
        "http_status": status,
        "output": output,
        "output_characters": len(output),
        "usage": usage,
        "finish_reason": finish_reason,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", default="http://127.0.0.1:8090",
        help="base URL of the isolated provider-fake instance",
    )
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")

    health_status, health = request_json(f"{base_url}/health")
    if health_status != 200 or health.get("status") != "ok":
        raise SystemExit("provider-fake health check failed")
    reset_status, _ = request_json(
        f"{base_url}/admin/reset", method="POST",
        headers={"Content-Type": "application/json"}, body={},
    )
    if reset_status != 200:
        raise SystemExit(f"provider-fake reset failed with HTTP {reset_status}")

    observations = []
    for case in CASES:
        large = infer(base_url, case, "large")
        mini = infer(base_url, case, "mini")
        observations.append({
            "feature": case["feature"],
            "capability": case["capability"],
            "task": case["task"],
            "provider": case["provider"],
            "synthetic_input": case["input"],
            "large": large,
            "mini": mini,
            "comparison": {
                "outputs_equal": large["output"] == mini["output"],
                "mini_to_large_character_ratio": round(
                    mini["output_characters"] / large["output_characters"], 4
                ) if large["output_characters"] else None,
            },
        })

    calls_status, calls_body = request_json(f"{base_url}/admin/calls?last=50")
    if calls_status != 200:
        raise SystemExit(f"provider-fake call log failed with HTTP {calls_status}")
    calls = calls_body if isinstance(calls_body, list) else calls_body.get("calls", [])
    if not isinstance(calls, list) or len(calls) != 8:
        raise SystemExit(f"expected exactly 8 isolated inference calls; observed {len(calls)}")

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "provider-fake; synthetic fixed inputs; no real provider or customer data",
        "configured_capabilities": {
            "ticket.classify": ["openai_large", "anthropic_large"],
            "ticket.suggest": ["anthropic_large", "openai_large"],
            "ticket.extract": ["openai_large", "anthropic_large"],
            "report.topics": ["anthropic_large", "openai_large"],
        },
        "observations": observations,
        "provider_admin_calls": calls,
        "limitations": [
            "One deterministic input per feature is an observation, not a quality evaluation.",
            "Results characterize provider-fake only, not real provider models.",
            "The suggest comparison is synchronous at the provider API; it does not measure F2 SSE latency.",
            "Topics uses a six-ticket sample, not the full 5,000-ticket report corpus.",
        ],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
