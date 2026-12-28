# Da integração frágil à arquitetura resiliente

## Visão geral

Este projeto evolui o helpdesk atrás de um AI Gateway self-hosted. O app conhece capacidades lógicas, não providers ou modelos físicos. F1 (classificação) e F4 (extração) são síncronas; F2 (sugestão) usa SSE; F3 (relatório de temas) usa Request-Reply assíncrono com Redis e um worker.

O Gateway concentra credenciais, roteamento, retries, timeout e governança. Em falha de um destino técnico, tenta o destino equivalente de outro provider. Se os dois destinos large falharem, F1/F4 falham explicitamente, F2 reporta erro no stream quando aplicável e F3 passa a `failed`. Nenhuma feature usa fallback mini.

## Diagnóstico da v1

Os registros abaixo são o diagnóstico da aplicação recebida na tag `v1-coupled`.

### Relatório mensal não termina pela borda

Comando:

```sh
curl -sS --max-time 90 \
  -H 'Content-Type: application/json' \
  -X POST http://localhost:8000/reports/topics \
  -d '{"start":"2026-08-01","end":"2026-08-31"}'
```

Observado: a borda encerrou em HTTP 504 após cerca de 30 s. Os lotes continuavam sendo processados no app após a desconexão. Causa: processamento síncrono e sequencial em `app/helpdesk/report.py`, chamadas sem timeout/retry em `app/helpdesk/llm.py` e timeout da borda em `edge/nginx.conf`.

### Sugestão deixa o atendente esperando

Comando:

```sh
curl -N -sS \
  -H 'Content-Type: application/json' \
  -X POST http://localhost:8000/tickets/reply-suggestion \
  -d '{"ticket_id":"diagnostic-suggestion","text":"Meu pedido chegou danificado e vou abrir uma reclamação no Procon."}'
```

Observado: a resposta chegou por inteiro ao fim da geração, no formato JSON da aplicação; o primeiro byte ficou próximo de 16 s. Causa: chamada síncrona em `app/helpdesk/suggestion.py` e `app/helpdesk/llm.py`, sem streaming.

### Instabilidade de provider derruba parte do helpdesk

Comando:

```sh
curl -sS -X POST http://localhost:8090/admin/reset
curl -sS -X POST http://localhost:8090/admin/failures \
  -H 'Content-Type: application/json' \
  -d '{"provider":"openai","model":"gpt-fake-large","mode":"error_500"}'
curl -sS -o /tmp/helpdesk-v1-classification.json \
  -w 'HTTP %{http_code} in %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  -X POST http://localhost:8000/tickets/classification \
  -d '{"ticket_id":"diagnostic-failure","text":"Meu pedido chegou danificado."}'
curl -sS http://localhost:8090/admin/calls
```

Observado: HTTP 500 e tentativas no provider primário, sem fallback. Causa: SDK/provider são chamados diretamente por feature em `app/helpdesk/classification.py` e `app/helpdesk/llm.py`.

### Troca de modelo exige rebuild

Comando usado em cópia descartável da tag:

```sh
sed -i 's/gpt-fake-large/gpt-fake-mini/' app/helpdesk/config.py
docker compose up -d --build --wait
curl -sS \
  -H 'Content-Type: application/json' \
  -X POST http://localhost:8000/tickets/classification \
  -d '{"ticket_id":"diagnostic-mini-model","text":"Meu pedido chegou danificado."}'
```

Observado: a troca exigiu alteração no código e rebuild da imagem da app; o provider recebeu `gpt-fake-mini`. Causa: nomes físicos fixados em `app/helpdesk/config.py` e usados pelas features.

## Como rodar

Na raiz do repositório:

```sh
cp .env.example .env
docker compose up -d --build --wait
curl -s http://localhost:8000/health
curl -s http://localhost:8000/ready
```

Executar testes unitários:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install pytest -r app/requirements.txt -r gateway/requirements.txt
python -m pytest -q tests/unit
```

Com `uv`, alternativa disponível:

```sh
uv venv .venv
uv pip install --python .venv/bin/python pytest -r app/requirements.txt -r gateway/requirements.txt
.venv/bin/python -m pytest -q tests/unit
```

Executar a caracterização contra a borda:

```sh
HELPDESK_BASE_URL=http://localhost:8000 \
  pytest -q tests/characterization/test_http_contracts.py
```

Gerar/reproduzir os artefatos de métrica das três versões:

```sh
METRICS_OUTPUT_DIR=/tmp/architecture-metrics \
  ./scripts/generate_architecture_metrics.sh \
  v1-coupled v1-coupled \
  v2-decoupled v2-decoupled \
  main main
```

O script de métrica e a régua estão em `metrics/architecture_metrics.py` e `docs/metrics/README.md`.

## Métrica

O script recebe o diretório de código e mede, por módulo de `app/helpdesk/`:

- `Ca`: módulos internos que importam o componente;
- `Ce`: módulos internos importados pelo componente;
- `I = Ce / (Ce + Ca)`, ou `0` quando ambos forem zero;
- `A`: classes que herdam `typing.Protocol` ou `abc.ABC` dividido pelo total de classes;
- `D = |A + I - 1|`.

Os resultados ficam em `metrics/results/v1-coupled.csv`, `metrics/results/v2-decoupled.csv` e `metrics/results/main.csv`, acompanhados dos gráficos A × I. A zona de dor é `A < 0.5`, `I < 0.5` e `D >= 0.5`.

A refatoração separou o cliente do gateway dos componentes de feature e manteve a composição no ponto de entrada da aplicação. Nenhuma exceção é concedida na leitura da métrica: os módulos que não precisam chamar o gateway não são aceitos como exceções.

O adaptador HTTP único fica em `app/helpdesk/gateway_adapter.py`; features dependem das portas/contratos e não do adaptador. Somente a composição em `app/helpdesk/application.py`/`asgi.py` monta o adaptador.

## Tabela de capacidades

| Feature | Capacidade lógica | Primário | Fallback técnico | Política sem large |
|---|---|---|---|---|
| F1 — classificação | `ticket.classify` | `openai_large` / `gpt-fake-large` | `anthropic_large` / `claude-fake-large` | falha explícita |
| F2 — sugestão | `ticket.suggest` | `anthropic_large` / `claude-fake-large` | `openai_large` / `gpt-fake-large` | stream JSON/SSE com `error` |
| F3 — relatório | `report.topics` | `anthropic_large` / `claude-fake-large` | `openai_large` / `gpt-fake-large` | job `failed` |
| F4 — extração | `ticket.extract` | `openai_large` / `gpt-fake-large` | `anthropic_large` / `claude-fake-large` | falha explícita |

O retry configurado permite até duas tentativas por destino, com backoff de 0.1 s. Os tempos/overrides estão em `gateway/config.yaml`. Não há fallback mini em nenhuma feature.

## Tabela de fallback

| Feature | Sem nenhum modelo large disponível |
|---|---|
| F1 — classificação | HTTP 503 com erro JSON sanitizado |
| F2 — JSON | HTTP 503 |
| F2 — SSE | HTTP 200 já iniciado pode terminar com evento `error` in-band |
| F3 — relatório | POST 202; status `failed`; GET do resultado HTTP 409 |
| F4 — extração | HTTP 503 com erro JSON sanitizado |

As decisões e evidências por feature estão em `docs/adr/0002-gateway-resiliencia-fallback-sse.md`.

## Fluxos

### F1 — classificação síncrona

```sh
curl -i -X POST http://localhost:8000/tickets/classification \
  -H 'Content-Type: application/json' \
  -d '{"ticket_id":"T-100","text":"Cliente relata cobrança duplicada no cartão."}'
```

### F2 — sugestão SSE

```sh
curl -N -i -X POST http://localhost:8000/tickets/reply-suggestion \
  -H 'Accept: text/event-stream' \
  -H 'Content-Type: application/json' \
  -d '{"ticket_id":"T-101","text":"Meu pedido atrasou. Preciso de uma previsão de entrega."}'
```

Os chunks chegam como `data: {"chunk":"..."}`. Conclusão normal: `event: end`. Falha no stream: `event: error` com `data` contendo `ticket_id` e `message`.

### F3 — relatório assíncrono

Envio do mês inteiro:

```sh
curl -i -X POST http://localhost:8000/reports/topics \
  -H 'Content-Type: application/json' \
  -d '{"start":"2026-08-01","end":"2026-08-31"}'
```

O retorno é HTTP 202 com `Location` e `Retry-After`. Consultar o status:

```sh
curl -i http://localhost:8000/reports/topics/status/<job_id>
```

Quando o status terminar com HTTP 303, o `Location` aponta para o recurso concluído:

```sh
curl -i http://localhost:8000/reports/topics/<job_id>
```

Status `failed` permanece com HTTP 200 enquanto o recurso do resultado responde HTTP 409.

### F4 — extração síncrona

```sh
curl -i -X POST http://localhost:8000/tickets/extraction \
  -H 'Content-Type: application/json' \
  -d '{"ticket_id":"T-102","text":"Pedido #605065: fone de ouvido bluetooth. Nota fiscal 123456."}'
```

## Troca de modelo

Os nomes físicos ficam em `gateway/config.yaml`, dentro dos aliases `openai_large` e `anthropic_large`. Por exemplo, para trocar o modelo físico de `openai_large`:

```yaml
models:
  openai_large:
    provider: openai
    model: gpt-fake-mini
```

Salve o arquivo e reinicie somente o Gateway:

```sh
docker compose restart gateway
```

Em seguida, envie uma classificação e confira `/admin/calls`:

```sh
curl -sS -X POST http://localhost:8000/tickets/classification \
  -H 'Content-Type: application/json' \
  -d '{"ticket_id":"T-SWAP","text":"Cliente relata cobrança duplicada no cartão."}'
curl -sS http://localhost:8090/admin/calls
```

O próximo registro deve usar o novo modelo físico; o serviço `app` não precisa ser reiniciado. Restaure o modelo original em `gateway/config.yaml` e reinicie o Gateway.

## Roteiro de governança

As chaves locais de demonstração estão em `gateway/config.yaml` e não são montadas no serviço app persistente.

```sh
gateway_call() {
  docker compose exec -T -e DEMO_GATEWAY_KEY="$1" app python -c '
import os, httpx
r = httpx.post(
    "http://gateway:8081/v1/completions",
    headers={"Authorization": "Bearer " + os.environ["DEMO_GATEWAY_KEY"]},
    json={"capability":"ticket.classify","task":"classify",
          "content":"Pedido de teste","max_output_tokens":2000},
)
print(f"HTTP {r.status_code}: {r.text}")
'
}
```

Orçamento:

```sh
curl -sS -X POST http://localhost:8090/admin/reset
gateway_call sk-helpdesk-budget-demo-0001
curl -sS http://localhost:8090/admin/calls
```

A chave de orçamento deve retornar HTTP 429 e o provider fake não deve registrar nova chamada.

Limite de requisições:

```sh
curl -sS -X POST http://localhost:8090/admin/reset
gateway_call sk-helpdesk-rate-demo-0001
gateway_call sk-helpdesk-rate-demo-0001
curl -sS http://localhost:8090/admin/calls
```

A segunda chamada deve retornar HTTP 429 e não aumentar o número de chamadas ao provider além da primeira chamada aceita.

## Mapa de decisões

| ADR | Nível | Resumo |
|---|---|---|
| [0001 — Métrica da zona de dor](docs/adr/0001-nao-inferir-estabilidade-zona-dor.md) | Software | Leitura da métrica sem exceções gerais |
| [0002 — Gateway, resiliencia e SSE](docs/adr/0002-gateway-resiliencia-fallback-sse.md) | Software | Posição do gateway, retries, fallback e limite do SSE |
| [0003 — Relatórios assíncronos](docs/adr/0003-relatorios-assincronos-redis-worker.md) | Software | Redis e worker para F3 |
| [0004 — Escopo corporativo de piloto](docs/adr/0004-politica-corporativa-escopo-piloto-simulado.md) | Corporativa | Escopo, providers e ambiente de piloto |
| [0005 — Gateway e capacidades](docs/adr/0005-gateway-self-hosted-e-capacidades.md) | Solução | Gateway self-hosted e capacidades lógicas |
| [0006 — Governança](docs/adr/0006-governanca-de-chaves-orcamentos-e-limites.md) | Solução | Chaves virtuais, orçamento e taxa |
| [0007 — Modos de execução](docs/adr/0007-modo-de-execucao-das-features.md) | Software | Síncrono, SSE e assíncrono por feature |

Plano de refatoração: `docs/refactoring-plan.md`.
