# Baseline diagnosis — coupled starter

This note records only behavior observed against the unmodified starter. Requests were sent through the local edge at `http://localhost:8000`; the fake provider's call log was inspected for routing and retry observations. The local stack was run under Compose project `helpdesk-baseline` with a temporary override that removed service `env_file` entries and supplied the fake credentials documented for the fake provider. No application, edge, provider-fake, or data files were changed for these measurements.

## Measured behavior

| Scenario | Observed result |
| --- | --- |
| `GET /health` | HTTP 200; `{"status":"ok"}`. |
| Classification, Portuguese text mentioning a damaged order and Procon | HTTP 200 in 1.146 s; `product_defect`, `high`. |
| Suggestion, English sample from initial baseline | HTTP 200 in 15.849 s; response was long and repetitive. Provider call was non-streaming and used `claude-fake-large`. |
| Suggestion, Portuguese damaged-product sample | HTTP 200; JSON keys were `ticket_id` and `suggestion`; suggestion length was 2,451 characters and began with the expected product-defect greeting. |
| Extraction, English sample from initial baseline | HTTP 200, but both `order_number` and `product` were `null`. |
| Extraction, Portuguese text containing an invoice number, `pedido nº 123456`, and `fone de ouvido bluetooth` | HTTP 200 in 1.226 s; extracted `#123456` and `fone de ouvido bluetooth`. |
| Topics report for 2026-08-01 | HTTP 200 in 9.719 s; 137 tickets, 15 topic groups. One non-streaming `claude-fake-large` call used 6,132 input and 360 output tokens; fake-provider duration was 9,803 ms. |
| Topics report for 2026-08-01 through 2026-08-31 | Edge returned HTTP 504 after 29.638 s. Four topic calls had been recorded at that point: three completed with HTTP 200 and one had no final status. The app was restarted to stop this in-flight synchronous report. |
| Simulated OpenAI `error_500` during classification | HTTP 500 after 1.438 s. The fake-provider call log showed three attempts on `gpt-fake-large` for `classify`. Failure mode was restored to `normal` and the call history reset. |

Classification, suggestion, and extraction requests recorded during the initial route probe used the physical `large` models: OpenAI `gpt-fake-large` for classification and extraction, and Anthropic `claude-fake-large` for suggestions. The API currently returns complete JSON responses for the suggestion route; the baseline probe did not observe an SSE stream.

## Characterization coverage

`tests/characterization/test_http_contracts.py` captures the starter's successful HTTP response shapes and missing-required-field rejection for each of the four feature routes. It is an integration test against the local edge, not an in-process unit test. Run it while the target stack is available:

```bash
pytest -q tests/characterization/test_http_contracts.py
```

The report characterization uses the fixed one-day fixture observed above. The 5,000-ticket report, mini-model quality, and additional failure modes have not yet been characterized. The HTTP 504 and retry observations are baseline findings, not acceptance behavior for the final architecture.
