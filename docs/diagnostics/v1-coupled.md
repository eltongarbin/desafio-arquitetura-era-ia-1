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

`tests/characterization/test_http_contracts.py` is an integration suite against the local edge, not an in-process unit test. Each success case compares the complete JSON body against `tests/characterization/expected_http_responses.json`; the four invalid-request cases check HTTP 422 and the `detail` shape. Run it from the checkout containing the current characterization suite while the target edge is available:

```bash
HELPDESK_BASE_URL="$EDGE_URL" uvx --python 3.12 pytest -q tests/characterization/test_http_contracts.py
```

The fixed one-day report fixture covers the complete 15-topic response observed above. The suite does not cover the 5,000-ticket report, mini-model quality, or the additional failure modes. The monthly-report timeout and retry observations recorded separately in this note are diagnostic findings, not acceptance behavior for the final architecture.

## Additional isolated reproductions — 2026-12-22

These are a separate reproduction run, not replacements for the original measurements above. F1–F3 were run against an unmodified `v1-coupled` snapshot in an isolated Compose project and a local fake provider. F4 used a disposable copy of that snapshot with one configuration change; it is not evidence from the unmodified tag or the staged/current checkout. No `.env` or other ignored file was read.

| Pain point | Additional measured result | Cause in the immutable v1 source |
| --- | --- | --- |
| F1 — provider failure and retry | With OpenAI `error_500` enabled for `gpt-fake-large`, classification returned HTTP 500 in 1.433203 s. `/admin/calls` showed three `classify` attempts, all HTTP 500, on that model. | `classification.classify` makes one direct `llm.call_openai` call and has no application fallback/catch around it (`v1-coupled:app/helpdesk/classification.py:10-15`). `llm.call_openai` directly invokes the synchronous SDK (`v1-coupled:app/helpdesk/llm.py:8,12-17`); the starter has no application-level alternate provider path. The three observed attempts are the SDK's retry behavior, not a fallback. |
| F2 — slow suggestion without streaming | The Portuguese suggestion returned HTTP 200; first byte was at 16.184649 s and total time was 16.185063 s. It was a complete JSON response containing `ticket_id` and `suggestion` (2,451 suggestion characters). The provider recorded `claude-fake-large`, task `suggest`, `stream:false`, duration 16,127 ms. | The route is a synchronous `def` (`v1-coupled:app/helpdesk/main.py:20-22`), and `suggest` waits on synchronous `llm.call_anthropic` (`v1-coupled:app/helpdesk/suggestion.py:5-7`; `v1-coupled:app/helpdesk/llm.py:20-26`). The Messages request does not set streaming. |
| F3 — monthly report exceeds edge timeout | For 2026-08-01 through 2026-08-31, the edge returned HTTP 504; first byte was at 30.012654 s and total time was 30.013777 s. Eleven seconds later, `/admin/calls` showed five `topics` calls: four completed with HTTP 200 and one still pending. The app was restarted after this capture. This confirms that the edge 504 did not itself stop app-side work. | `report.topics` walks batches in a sequential loop and waits for one Anthropic response per batch (`v1-coupled:app/helpdesk/report.py:7-22`); configuration sets 150 tickets per call (`v1-coupled:app/helpdesk/config.py:17-18`). The route and provider call are synchronous (`v1-coupled:app/helpdesk/main.py:30-32`; `v1-coupled:app/helpdesk/llm.py:20-26`). The edge closes a request after 30 seconds without an upstream byte (`v1-coupled:edge/nginx.conf:19-23`); that is a client-facing timeout, not proof of cancellation. |
| F4 — change model | In a disposable copy, changing the classification model from `gpt-fake-large` to `gpt-fake-mini` and rebuilding/recreating `app` produced HTTP 200 in 0.413568 s. The response was `{"ticket_id":"diagnostic-mini-model","category":"product_defect","priority":"high"}`. The provider logged `gpt-fake-mini`, task `classify`, HTTP 200, duration 389 ms. The image changed from `sha256:5b9521219881a494ebcb7cd2c207d806215a71e0d230aa3022905fbe93d5b957` to `sha256:caf52cd7bf9061bfc9c40c2c97a66df1b85c493b59195c622b9c76cda57c4516`. | The model is a source constant (`v1-coupled:app/helpdesk/config.py:9-13`), consumed by classification (`v1-coupled:app/helpdesk/classification.py:10-12`). The Dockerfile copies the application into the image (`v1-coupled:app/Dockerfile:3-6`), so this experiment required a code/config edit and app image rebuild/recreation, rather than a runtime destination change. The tagged snapshot itself was not modified. |

### Isolated setup and reproduction commands

The following creates a detached worktree at the immutable tag and runs a local fake provider with fake credentials only. It disables Compose's automatic `.env` loading and removes both services' inherited `env_file` entries. The override deliberately does **not** replace the edge volume: the base `compose.yaml` already mounts `./edge/nginx.conf` as the Nginx config file. The diagnostic directory is created under `$HOME` so Docker Desktop can access its bind mounts. Run only against this local fake provider, never a shared provider.

```bash
export REPO_ROOT="$(git rev-parse --show-toplevel)"
export DIAG_ROOT="$(mktemp -d "$HOME/helpdesk-v1diag.XXXXXX")"
git -C "$REPO_ROOT" worktree add --detach "$DIAG_ROOT/v1" v1-coupled
cat > "$DIAG_ROOT/override.yaml" <<'YAML'
services:
  provider-fake:
    env_file: !reset []
    environment:
      FAKE_OPENAI_KEY: sk-fake-openai-0001
      FAKE_ANTHROPIC_KEY: sk-ant-fake-0001
    ports: !override
      - "127.0.0.1::8090"
  app:
    env_file: !reset []
    environment:
      FAKE_OPENAI_KEY: sk-fake-openai-0001
      FAKE_ANTHROPIC_KEY: sk-ant-fake-0001
  edge:
    ports: !override
      - "127.0.0.1::80"
YAML
export COMPOSE_DISABLE_ENV_FILE=1
PROJECT_NAME="helpdesk-v1-diag-${RANDOM}"
dc() { docker compose -p "$PROJECT_NAME" -f "$DIAG_ROOT/v1/compose.yaml" -f "$DIAG_ROOT/override.yaml" "$@"; }
dc up -d --build --wait
export EDGE_URL="http://$(dc port edge 80)"
export FAKE_URL="http://$(dc port provider-fake 8090)"
docker inspect "$(dc ps -q app)" --format 'v1 app image: {{.Image}}'
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' "$EDGE_URL/health"
```

For the isolated v2 stack, use a separate worktree, Compose project, and override. The gateway's inherited `env_file` must be cleared too:

```bash
git -C "$REPO_ROOT" worktree add --detach "$DIAG_ROOT/v2" v2-decoupled
cat > "$DIAG_ROOT/v2-override.yaml" <<'YAML'
services:
  provider-fake:
    env_file: !reset []
    environment:
      FAKE_OPENAI_KEY: sk-fake-openai-0001
      FAKE_ANTHROPIC_KEY: sk-ant-fake-0001
    ports: !override
      - "127.0.0.1::8090"
  gateway:
    env_file: !reset []
    environment:
      FAKE_OPENAI_KEY: sk-fake-openai-0001
      FAKE_ANTHROPIC_KEY: sk-ant-fake-0001
  app:
    env_file: !reset []
    environment:
      FAKE_OPENAI_KEY: sk-fake-openai-0001
      FAKE_ANTHROPIC_KEY: sk-ant-fake-0001
  edge:
    ports: !override
      - "127.0.0.1::80"
YAML
V2_PROJECT="helpdesk-v2-contracts-${RANDOM}"
dc2() { docker compose -p "$V2_PROJECT" -f "$DIAG_ROOT/v2/compose.yaml" -f "$DIAG_ROOT/v2-override.yaml" "$@"; }
dc2 up -d --build --wait
export EDGE2_URL="http://$(dc2 port edge 80)"
export FAKE2_URL="http://$(dc2 port provider-fake 8090)"
```

Run the same checkout's characterization suite against each stack, changing only the edge URL:

```bash
(cd "$REPO_ROOT" && HELPDESK_BASE_URL="$EDGE_URL" uvx --python 3.12 pytest -q tests/characterization/test_http_contracts.py)
(cd "$REPO_ROOT" && HELPDESK_BASE_URL="$EDGE2_URL" uvx --python 3.12 pytest -q tests/characterization/test_http_contracts.py)
```

For all diagnostic scenarios, capture `/admin/calls` before a final reset: `POST /admin/reset` restores failure modes to `normal` and clears the call history.

**F1 — classification under `error_500`:**

```bash
curl -sS -X POST "$FAKE_URL/admin/reset"
curl -sS -X POST "$FAKE_URL/admin/failures" \
  -H 'Content-Type: application/json' \
  -d '{"provider":"openai","model":"gpt-fake-large","mode":"error_500"}'
curl -sS -o /tmp/helpdesk-v1-classification.json \
  -w 'HTTP %{http_code} in %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  -X POST "$EDGE_URL/tickets/classification" \
  -d '{"ticket_id":"diagnostic-failure","text":"Meu pedido chegou danificado. Vou abrir uma reclamação no Procon."}'
curl -sS "$FAKE_URL/admin/calls"  # capture before reset
curl -sS -X POST "$FAKE_URL/admin/reset"
```

**F2 — suggestion timing and response mode:**

```bash
curl -sS -X POST "$FAKE_URL/admin/reset"
curl -N -sS -o /tmp/helpdesk-v1-suggestion.json \
  -w 'HTTP %{http_code}; first byte %{time_starttransfer}s; total %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  -X POST "$EDGE_URL/tickets/reply-suggestion" \
  -d '{"ticket_id":"diagnostic-suggestion","text":"Meu pedido chegou danificado e vou abrir uma reclamação no Procon."}'
curl -sS "$FAKE_URL/admin/calls"
```

**F3 — monthly report and ongoing work after the edge response:**

```bash
curl -sS -X POST "$FAKE_URL/admin/reset"
curl -sS --max-time 90 -D /tmp/helpdesk-v1-report.headers \
  -o /tmp/helpdesk-v1-report.json \
  -w 'HTTP %{http_code}; first byte %{time_starttransfer}s; total %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  -X POST "$EDGE_URL/reports/topics" \
  -d '{"start":"2026-08-01","end":"2026-08-31"}'
curl -sS "$FAKE_URL/admin/calls"  # capture, then poll again to observe progress
# After recording the final call log, restart app to stop the pending report:
dc restart app
```

**F4 — model change only in a disposable copy:** archive the tag into a separate directory, edit that copy only, and use a separate Compose project. The captured base and rebuilt app image IDs are recorded in the result table above.

```bash
export F4_DIR="$DIAG_ROOT/f4"
mkdir -p "$F4_DIR"
git -C "$REPO_ROOT" archive v1-coupled | tar -x -C "$F4_DIR"
python3 -I -c 'import os; from pathlib import Path; p=Path(os.environ["F4_DIR"])/"app/helpdesk/config.py"; s=p.read_text(); q=chr(34); old="CLASSIFICATION_MODEL = "+q+"gpt-fake-large"+q; new="CLASSIFICATION_MODEL = "+q+"gpt-fake-mini"+q; assert s.count(old)==1; p.write_text(s.replace(old,new))'
F4_PROJECT="helpdesk-v1-f4-${RANDOM}"
dc4() { docker compose -p "$F4_PROJECT" -f "$F4_DIR/compose.yaml" -f "$DIAG_ROOT/override.yaml" "$@"; }
dc4 up -d --build --wait
docker inspect "$(dc4 ps -q app)" --format 'F4 app image: {{.Image}}'
export EDGE4_URL="http://$(dc4 port edge 80)"
export FAKE4_URL="http://$(dc4 port provider-fake 8090)"
curl -sS -X POST "$FAKE4_URL/admin/reset"
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' \
  -H 'Content-Type: application/json' -X POST "$EDGE4_URL/tickets/classification" \
  -d '{"ticket_id":"diagnostic-mini-model","text":"Meu pedido chegou danificado. Vou abrir uma reclamação no Procon."}'
curl -sS "$FAKE4_URL/admin/calls"
```

Do not apply the config edit to the immutable worktree or the current checkout. After capturing the fake-provider calls, the pending F3 request was stopped by restarting the isolated app.

The current checkout's characterization suite was used as the harness against both isolated tagged applications; the immutable worktrees were not edited. On 2026-12-23, using Python 3.12 and pytest via `uvx`, the results were:

| Target edge | Result |
| --- | --- |
| `v1-coupled` | **8 passed in 27.71 s** |
| `v2-decoupled` | **8 passed in 27.74 s** |

Each run checks four complete successful JSON bodies and four invalid-request responses. These are response-contract checks; they do not add latency, streaming, retry/fallback, full-month-report, or model-quality assertions.

To stop the stacks and remove both diagnostic worktrees and files after capturing the results:

```bash
dc down --remove-orphans
dc2 down --remove-orphans
dc4 down --remove-orphans
git -C "$REPO_ROOT" worktree remove "$DIAG_ROOT/v1"
git -C "$REPO_ROOT" worktree remove "$DIAG_ROOT/v2"
rm -rf "$DIAG_ROOT"
```

## v2 comparison status

**Historical status at the time of the original review:** a `v2-decoupled` tag/ref was not found in the local repository or configured remote, so no v2 characterization execution or v1/v2 test-tree parity comparison was claimed. The staged/current working tree was correctly not treated as a substitute for an immutable ref.

**Update, 2026-12-23:** local immutable refs were subsequently resolved. The v1 application tree matches `main`, the two refs have identical `tests/characterization/` trees, and the current checkout's complete-body HTTP suite passed against both isolated tagged applications (8/8 each; see results above). A separate native synchronous v1→v2 comparison is documented in [`current-architecture.md`, section 10](current-architecture.md) and [`refactoring-plan.md`, revision 0.7](../refactoring-plan.md); that comparison uses a synthetic local workload and does not isolate gateway causality.
