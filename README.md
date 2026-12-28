# Da integração frágil à arquitetura resiliente: IA em produção num helpdesk

## Descrição

Neste desafio você recebe uma aplicação com IA do jeito que ela costuma nascer (acoplada, síncrona, com o provider espalhado pelo código), mede o quanto isso custa e a leva, com decisões registradas e evidência medida, até um estado em que trocar de modelo ou de provider é uma mudança de configuração, e não um projeto.

A aplicação é entregue em Python com FastAPI, e a evolução continua nessa stack. As ferramentas (gateway, testes, medição) ficam a seu critério. As decisões de arquitetura, como o modo de execução de cada feature e a política de fallback, partem das características do contrato e precisam cumprir os critérios de aceite. Cada decisão precisa estar registrada, justificada pelos fatos do problema e comprovada por um efeito observável. O escopo é o que está descrito aqui: componentes, features ou camadas que os requisitos não pedem não são avaliados e só aumentam o que você precisa justificar.

## Cenário

O helpdesk de uma loja online colocou IA em quatro pontos do atendimento. Quem fez foi rápido: cada feature chama o SDK do provider direto de dentro do código, uma usa a OpenAI e outra a Anthropic porque "funcionou melhor no teste", as chaves ficam na configuração da aplicação e tudo responde de forma síncrona. Esse código é o `app/` do repositório base.

Três meses depois, a conta chegou. O relatório mensal de temas nunca termina: a requisição morre no proxy da empresa. O atendente olha 15 segundos para uma tela parada esperando a sugestão de resposta. Na última instabilidade de um provider, metade do helpdesk parou junto. E trocar um modelo por outro mais barato exige deploy, porque o nome do modelo está no código.

Você é a pessoa de arquitetura que vai conduzir essa virada. Primeiro, reproduz as dores do sistema que herdou e mede o problema. Depois, planeja, refatora com um agente de IA usando a métrica como juiz, coloca um gateway na frente dos providers e decide, feature por feature, como cada chamada deve ser executada. No fim, qualquer pessoa do time precisa conseguir trocar um modelo, derrubar um provider ou estourar um orçamento e ver o sistema se comportar exatamente como os ADRs dizem.

## Sobre o foco do desafio

O foco é arquitetura, não prompt nem qualidade de texto gerado. Por isso o repositório base traz um provider simulado (`provider-fake`) que imita as APIs da OpenAI e da Anthropic, responde de forma determinística, cobra tokens, tem latência realista e falha sob comando. O fluxo do avaliador roda inteiramente contra ele, sem chave paga. Você pode usar providers reais durante o desenvolvimento se quiser, mas nada da entrega pode depender deles.

Algumas situações no starter travam de propósito. Cada uma tem uma pista (seção Fricções propositais): a intenção é você descobrir a solução, não sofrer no escuro.

## Objetivo

Entregar, num fork público do repositório base, o diagnóstico da aplicação recebida, as decisões de arquitetura registradas (ADRs e plano de refatoração), a medição de acoplamento das três versões e a aplicação evoluída atrás de um AI Gateway, com os modos de execução decididos. O detalhe de cada peça está em Entregável, e os caminhos, em Estrutura obrigatória do entregável.

## Repositório base

https://github.com/devfullcycle/desafio-arquitetura-era-ia-1

Faça o fork e trabalhe na `main` do seu fork. Para conhecer o terreno:

```
cp .env.example .env
docker compose up -d --build --wait
curl -s localhost:8000/health
curl -s -X POST localhost:8000/tickets/classification -H "Content-Type: application/json" \
  -d '{"ticket_id": "TK-00042", "text": "Meu pedido #481516 não chegou e já passou do prazo, urgente"}'
```

O compose sobe o `provider-fake`, a borda (serviço `edge`) e a aplicação (serviço `app`). O `--wait` faz o comando só retornar quando os serviços estiverem saudáveis.

No seu fork, o `README.md` passa a ser o seu (seções obrigatórias em Entregável). O enunciado continua disponível no repositório base.

Para o roteiro reproduzível e os limites entre o runtime do Compose e os caminhos testados separadamente, veja o [diagnóstico da arquitetura atual](docs/diagnostics/current-architecture.md).

## Caracterização HTTP

Com a pilha local disponível na borda configurada por `HELPDESK_BASE_URL` (padrão `http://localhost:8000`), execute:

```bash
pytest -q tests/characterization/test_http_contracts.py
```

A suíte tem oito casos: uma resposta HTTP de sucesso e uma rejeição por campo obrigatório ausente para cada uma das quatro rotas de funcionalidade. Ela caracteriza formato/status da resposta e validação de entrada; não mede latência, streaming/primeiro byte, retries, fallback ou qualidade dos modelos. Para o histórico reproduzível da v1 acoplada e as causas verificadas no código daquela versão, consulte o [diagnóstico da v1](docs/diagnostics/v1-coupled.md).

## Visão geral

Na `main`, o helpdesk FastAPI continua atrás da borda local e envia inferências ao Gateway self-hosted por capacidades lógicas; o único adaptador HTTP do app fica em `app/helpdesk/gateway_adapter.py`. O Gateway mantém as credenciais e escolhe entre os destinos `large` configurados. F1 (classificação) e F4 (extração) respondem síncrono em JSON, F2 (sugestão) transmite SSE, e F3 (relatório) usa Request-Reply assíncrono com Redis e `report-worker`.

Se um destino falhar, o Gateway aplica as tentativas configuradas e pode seguir para o destino equivalente de outro provider. Se todos os destinos `large` falharem, as features falham explicitamente: JSON síncrono retorna erro HTTP, F2 informa falha no próprio stream se ele já começou, e F3 termina em estado `failed`, sem fabricar resultado. Nenhuma feature usa `mini` como fallback. O provider é simulado; esses limites e resultados não constituem garantia de produção nem avaliação de qualidade de providers reais.

## Diagnóstico da v1

As quatro dores foram reproduzidas em 2026-12-22 contra a tag imutável `v1-coupled`, pela borda local e usando somente o `provider-fake`. Os comandos abaixo usam `$EDGE_URL` e `$FAKE_URL` do [setup isolado reproduzível](docs/diagnostics/v1-coupled.md); F4 usa uma cópia descartável separada. Nenhum resultado abaixo é atribuído ao candidato staged como se fosse uma versão imutável.

### F1 — falha do provider e retries

```bash
curl -sS -X POST "$FAKE_URL/admin/reset"
curl -sS -X POST "$FAKE_URL/admin/failures" \
  -H 'Content-Type: application/json' \
  -d '{"provider":"openai","model":"gpt-fake-large","mode":"error_500"}'
curl -sS -o /tmp/helpdesk-v1-classification.json \
  -w 'HTTP %{http_code} in %{time_total}s\n' \
  -H 'Content-Type: application/json' -X POST "$EDGE_URL/tickets/classification" \
  -d '{"ticket_id":"diagnostic-failure","text":"Meu pedido chegou danificado. Vou abrir uma reclamação no Procon."}'
curl -sS "$FAKE_URL/admin/calls"
```

**Resultado observado:** HTTP 500 em 1.433203 s; o provider registrou três tentativas `classify` em `gpt-fake-large`, todas HTTP 500. **Causa:** chamada síncrona direta ao SDK e ausência de fallback/captura alternativa na aplicação (`app/helpdesk/classification.py:10-15`, `app/helpdesk/llm.py:8,12-17`).

### F2 — sugestão lenta sem streaming

```bash
curl -N -sS -o /tmp/helpdesk-v1-suggestion.json \
  -w 'HTTP %{http_code}; first byte %{time_starttransfer}s; total %{time_total}s\n' \
  -H 'Content-Type: application/json' -X POST "$EDGE_URL/tickets/reply-suggestion" \
  -d '{"ticket_id":"diagnostic-suggestion","text":"Meu pedido chegou danificado e vou abrir uma reclamação no Procon."}'
curl -sS "$FAKE_URL/admin/calls"
```

**Resultado observado:** HTTP 200; primeiro byte em 16.184649 s e total de 16.185063 s. O provider registrou `claude-fake-large`, `stream:false`, duração de 16.127 s; a resposta JSON tinha 2.451 caracteres no campo `suggestion`. **Causa:** rota e chamada ao SDK síncronas, sem resposta streaming (`app/helpdesk/main.py:20-22`, `app/helpdesk/suggestion.py:5-7`, `app/helpdesk/llm.py:20-26`).

### F3 — relatório mensal excede o timeout da borda

```bash
curl -sS --max-time 90 -D /tmp/helpdesk-v1-report.headers \
  -o /tmp/helpdesk-v1-report.json \
  -w 'HTTP %{http_code}; first byte %{time_starttransfer}s; total %{time_total}s\n' \
  -H 'Content-Type: application/json' -X POST "$EDGE_URL/reports/topics" \
  -d '{"start":"2026-08-01","end":"2026-08-31"}'
sleep 11
curl -sS "$FAKE_URL/admin/calls"
```

**Resultado observado:** HTTP 504 em 30.012654 s; 11 s depois, o provider mostrava cinco chamadas `topics` — quatro HTTP 200 e uma ainda pendente. **Causa:** lotes processados sequencialmente com chamadas síncronas; o timeout de 30 s da borda encerra a espera HTTP, mas não comprova cancelamento do trabalho na aplicação (`app/helpdesk/report.py:7-22`, `app/helpdesk/config.py:17-18`, `app/helpdesk/main.py:30-32`, `app/helpdesk/llm.py:20-26`, `edge/nginx.conf:19-23`).

### F4 — trocar o modelo requer rebuild da aplicação

Na cópia descartável `$F4_DIR` da tag, com `dc4`, `$EDGE4_URL` e `$FAKE4_URL` preparados conforme o [roteiro detalhado](docs/diagnostics/v1-coupled.md), a reprodução é:

```bash
python3 -I -c 'import os; from pathlib import Path; p=Path(os.environ["F4_DIR"])/"app/helpdesk/config.py"; s=p.read_text(); q=chr(34); old="CLASSIFICATION_MODEL = "+q+"gpt-fake-large"+q; new="CLASSIFICATION_MODEL = "+q+"gpt-fake-mini"+q; assert s.count(old)==1; p.write_text(s.replace(old,new))'
dc4 up -d --build --wait
curl -sS -X POST "$FAKE4_URL/admin/reset"
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' \
  -H 'Content-Type: application/json' -X POST "$EDGE4_URL/tickets/classification" \
  -d '{"ticket_id":"diagnostic-mini-model","text":"Meu pedido chegou danificado. Vou abrir uma reclamação no Procon."}'
curl -sS "$FAKE4_URL/admin/calls"
```

**Resultado observado:** HTTP 200 em 0.413568 s, com `{"ticket_id":"diagnostic-mini-model","category":"product_defect","priority":"high"}`; o fake provider confirmou `gpt-fake-mini` (`classify`, HTTP 200, 389 ms). A imagem da app mudou de `sha256:5b9521219881a494ebcb7cd2c207d806215a71e0d230aa3022905fbe93d5b957` para `sha256:caf52cd7bf9061bfc9c40c2c97a66df1b85c493b59195c622b9c76cda57c4516`. **Causa:** modelo fixado como constante e código copiado para a imagem Docker, exigindo alteração e rebuild, em vez de trocar destino em runtime (`app/helpdesk/config.py:9-13`, `app/helpdesk/classification.py:10-12`, `app/Dockerfile:3-6`). A tag e o checkout de trabalho não foram alterados para esse teste.

### Estado da caracterização

A suíte de contrato HTTP foi preparada para a aplicação recebida e para a evolução desacoplada. As tags `v1-coupled` e `v2-decoupled` devem existir no clone e o diretório `tests/characterization/` deve permanecer idêntico entre elas; valide a paridade com `git diff v1-coupled v2-decoupled -- tests/characterization/` e execute `pytest -q tests/characterization/test_http_contracts.py` contra o runtime isolado correspondente.

## Como rodar

Com Docker Compose disponível, suba o runtime integrado (app, Gateway, provider fake, Redis e worker de relatórios) e confira os serviços e os endpoints de saúde:

```sh
docker compose up -d --build --wait
docker compose ps
curl -i http://localhost:8000/health
curl -i http://localhost:8000/ready
```

Para encerrar sem apagar o volume nomeado do Redis:

```sh
docker compose down
```

Para executar os testes Python localmente:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install pytest -r app/requirements.txt -r gateway/requirements.txt
python -m pytest -q tests/unit
```

Se o Python da máquina não incluir `ensurepip`, use `uv`:

```sh
uv venv .venv
uv pip install --python .venv/bin/python pytest -r app/requirements.txt -r gateway/requirements.txt
.venv/bin/python -m pytest -q tests/unit
```

Para a suíte HTTP de caracterização, mantenha o runtime do Compose disponível e use
a URL publicada pela borda (padrão `http://localhost:8000`; o exemplo abaixo usa
uma porta alternativa apenas quando `8000` já está ocupado no ambiente):

```sh
HELPDESK_BASE_URL=http://localhost:8000 pytest -q tests/characterization/test_http_contracts.py
```

A reprodução dos artefatos de referência e do snapshot `main` registrado é:

```sh
METRICS_OUTPUT_DIR=/tmp/architecture-metrics ./scripts/generate_architecture_metrics.sh \
  v1-coupled v1-coupled \\
  v2-decoupled v2-decoupled \\
  tree:c9d1458b64cff7e5d453ef32eca55b184c1cf1c9 main
```

Para medir o conteúdo atual de `app/helpdesk/` no worktree, incluindo alterações staged, unstaged e arquivos não rastreados não ignorados, sem alterar o índice real nem substituir `metrics/results/*`:

```sh
tmp_index=$(mktemp)
trap 'rm -f "$tmp_index"' EXIT
GIT_INDEX_FILE="$tmp_index" git read-tree HEAD
GIT_INDEX_FILE="$tmp_index" git add -A -- app/helpdesk
index_tree=$(GIT_INDEX_FILE="$tmp_index" git write-tree)
helpdesk_tree=$(git rev-parse "${index_tree}:app/helpdesk")
METRICS_OUTPUT_DIR=/tmp/main-worktree ./scripts/generate_architecture_metrics.sh \
  "tree:$helpdesk_tree" main-worktree
```

O primeiro comando escreve os resultados em `/tmp/architecture-metrics`; o segundo gera em `/tmp/main-worktree`. O marcador `.revision` identifica a subárvore exata de `app/helpdesk/`: o artifact `main` versionado foi medido a partir do worktree registrado por `tree:c9d1458b64cff7e5d453ef32eca55b184c1cf1c9`, não de um commit nem apenas do índice Git. O script documenta as fórmulas e os arquivos de saída em [`docs/metrics/README.md`](docs/metrics/README.md).

## Métrica

A métrica arquitetural reporta os valores por classe/módulo medidos; ela não é uma nota de qualidade do produto. O escopo é composto pelos módulos Python em `app/helpdesk/` e seus subpacotes, exceto `__init__.py`; imports externos e da biblioteca padrão não entram nos acoplamentos internos. As definições usadas são:

- `Ca` é o número de módulos internos que importam o componente.
- `Ce` é o número de dependências internas distintas importadas pelo componente.
- `I = Ce / (Ce + Ca)`; se ambos forem zero, `I = 0`.
- `A` é a fração de classes que herdam de `Protocol` ou `ABC`.
- `D = |A + I - 1|`.
- A zona de dor é estrita: `A < 0,5`, `I < 0,5` e `D >= 0,5`.

A evolução dos snapshots registrados é:

| Snapshot | Módulos na zona de dor estrita |
|---|---|
| `v1-coupled` | `config`, `llm`, `schemas` |
| `v2-decoupled` | `schemas`, `tickets` |
| `main-a11770…` (histórico) | `classification`, `extraction`, `gateway_adapter`, `ports`, `report`, `report_jobs`, `suggestion` |
| `main` atual (`tree:c9d1458…`) | Nenhum |

Da v1 para a v2, `config` e `llm` saíram da zona; `schemas` permaneceu e `tickets` entrou. No snapshot histórico `main-a11770…`, `schemas` e `tickets` já estavam fora, mas os sete módulos listados passaram a satisfazer simultaneamente as três desigualdades estritas. Esse resultado continua preservado como histórico em `metrics/results/main-a11770.*`; ele não descreve o `main` atual.

A medição atual de `main` foi gerada sobre o snapshot de trabalho de `app/helpdesk/` identificado por `tree:c9d1458b64cff7e5d453ef32eca55b184c1cf1c9`. Nesse snapshot, os sete módulos anteriormente apontados e os demais componentes não satisfazem em conjunto a condição estrita. Alguns valores ficam exatamente em `A = 0,50` ou `I = 0,50`; por definição, a igualdade não satisfaz `< 0,5` e não é exceção à régua. A arquitetura separa o contrato de inferência e a composição do adaptador do gateway, e distribui o trabalho de relatório entre contrato, orquestração, armazenamento e worker. O CSV completo e os detalhes de proveniência estão em [`docs/metrics/README.md`](docs/metrics/README.md).

A [ADR 0001](docs/adr/0001-nao-inferir-estabilidade-zona-dor.md) não concede exceções. O snapshot histórico `a11770…` falhava no critério; a medição atual não registra nenhum componente como exceção e atende à condição descrita no critério de aceite. O marcador da medição atual identifica uma subárvore do worktree, não um commit.

## Tabela de capacidades

O app solicita uma capacidade lógica; aliases e ordem de destinos ficam no Gateway (`gateway/config.yaml`). Os nomes de modelo físico locais abaixo são do provider fake, não uma declaração de modelo configurado para produção.

| Feature | Capacidade | Destino primário → fallback | Modelos fake locais |
|---|---|---|---|
| F1 — classificação | `ticket.classify` | `openai_large` → `anthropic_large` | `gpt-fake-large` → `claude-fake-large` |
| F2 — sugestão | `ticket.suggest` | `anthropic_large` → `openai_large` | `claude-fake-large` → `gpt-fake-large` |
| F3 — relatório | `report.topics` | `anthropic_large` → `openai_large` | `claude-fake-large` → `gpt-fake-large` |
| F4 — extração | `ticket.extract` | `openai_large` → `anthropic_large` | `gpt-fake-large` → `claude-fake-large` |

Cada destino recebe até duas tentativas, com backoff compartilhado de 0,1 s; isso significa duas tentativas totais por destino, não uma tentativa mais duas repetições. A política compartilhada do Gateway tem timeout de operação upstream de 18 s e deadline total de 22 s. Para requisições não-streaming, F1 sobrescreve para 2 s/12 s e F4 para 13 s/15 s. Esses overrides não se aplicam a F2 SSE; nesse caminho o Gateway usa a política compartilhada e o primeiro texto yielded pelo gerador encerra a possibilidade de failover. O timeout HTTPX de leitura da aplicação para SSE é de 13 s por inatividade, com conexão de 1 s; não é deadline total do stream.

Não há fallback para `mini` em nenhuma feature. Em F3, o limite de até oito lotes paralelos é interno ao cálculo do relatório, não oito jobs simultâneos por worker; a entrega é at-least-once, não exactly-once. Ver [ADR 0002](docs/adr/0002-gateway-resiliencia-fallback-sse.md) e [ADR 0003](docs/adr/0003-relatorios-assincronos-redis-worker.md).

## Tabela de fallback

Com ambos os destinos `large` falhando e as tentativas esgotadas, o contrato falha de forma explícita. O status da submissão F3 permanece `202`, pois ele só confirma o aceite do job; a falha é observada no polling e no recurso de resultado.

| Feature / caminho | Comportamento após esgotar os destinos `large` |
|---|---|
| F1 — classificação | HTTP 503 com erro JSON sanitizado. |
| F2 — caminho JSON | HTTP 503. |
| F2 — caminho SSE | HTTP 200 já iniciado, seguido de evento SSE `error` in-band; não há evento `end` nem troca de provider depois do primeiro texto yielded. |
| F3 — relatório | `POST` retorna HTTP 202; o status do job retorna HTTP 200 com `state: failed` e motivo genérico; o GET do resultado retorna HTTP 409. |
| F4 — extração | HTTP 503 com erro JSON sanitizado. |

Erros upstream 429/5xx e falhas de transporte são candidatos a retry no caminho não-streaming; outros 4xx não são repetidos e viram erro sanitizado HTTP 502. Fallback técnico entre os dois destinos não prova equivalência semântica. Os ensaios correspondentes usam provider fake; consulte [ADR 0002](docs/adr/0002-gateway-resiliencia-fallback-sse.md) para o limite de fallback SSE e as evidências por feature.

## Fluxos

Os exemplos usam a borda publicada em `localhost:8000`. O corpo de ticket compartilhado por F1, F2 e F4 contém `ticket_id` e `text`.

**F1 — classificação síncrona:**

```sh
curl -i http://localhost:8000/tickets/classification \\
  -H 'Content-Type: application/json' \\
  -d '{"ticket_id":"T-100","text":"Cliente relata cobrança duplicada no cartão."}'
```

**F2 — sugestão SSE:**

```sh
curl -N -i http://localhost:8000/tickets/reply-suggestion \\
  -H 'Content-Type: application/json' \\
  -H 'Accept: text/event-stream' \\
  -d '{"ticket_id":"T-101","text":"Meu pedido atrasou. Preciso de uma previsão de entrega."}'
```

Cada trecho chega como `data: {"chunk": ...}`; a conclusão normal é `event: end`. O cliente também precisa tratar `event: error` in-band: HTTP 200 não garante que um stream iniciado tenha terminado com sucesso.

**F3 — submissão, polling e resultado assíncrono:**

```sh
curl -i -X POST http://localhost:8000/reports/topics \\
  -H 'Content-Type: application/json' \\
  -d '{"start":"2026-12-01","end":"2026-12-31"}'
```

Guarde o valor do cabeçalho `Location` retornado pelo POST (e respeite `Retry-After`). Neste serviço, `Location` é um caminho relativo como `/reports/topics/status/<job_id>`; acrescente a origem da borda e repita a consulta até concluir:

```sh
curl -i -L 'http://localhost:8000/reports/topics/status/<job_id>'
```

Enquanto o job estiver pendente/executando, o status responde HTTP 200 com progresso; quando concluído, responde HTTP 303 para o recurso de resultado, que o `-L` segue. Se falhar, o status permanece HTTP 200 com `state: failed` e o GET do recurso responde HTTP 409. No Compose, Redis é obrigatório; o fallback process-local não substitui o store compartilhado.

**F4 — extração síncrona:**

```sh
curl -i http://localhost:8000/tickets/extraction \\
  -H 'Content-Type: application/json' \\
  -d '{"ticket_id":"T-102","text":"Pedido #605065: fone de ouvido bluetooth. Nota fiscal 123456."}'
```

## Troca de modelo

Para demonstrar uma troca somente para F1, edite a ordem da capability em `gateway/config.yaml`, mantendo aliases existentes e fallback configurado:

```yaml
capabilities:
  ticket.classify: [anthropic_large, openai_large]
```

Salve o arquivo e reinicie apenas o Gateway para ele recarregar a configuração:

```sh
docker compose restart gateway
```

Envie uma requisição de classificação e confira `/admin/calls` no provider fake (`http://localhost:8090/admin/calls`): o primeiro destino deve ser `claude-fake-large`, e o segundo continua sendo `gpt-fake-large` se o primeiro falhar. Para restaurar a configuração original, volte a ordem para `[openai_large, anthropic_large]` e reinicie o Gateway. Não altere o app nem exponha chaves de provider: roteamento, ordem e credenciais são responsabilidade do Gateway.

## Roteiro de governança

Os limites abaixo existem para demonstrar recusa antes da chamada upstream. São valores locais de teste, não limites corporativos, financeiros mensais ou de produção. As chaves `budget-demo` e `rate-demo` estão no Gateway e deliberadamente não são montadas no ambiente normal do app. Para testar, use o container do app apenas como cliente de rede interno; o snippet injeta a chave no processo de teste, não no serviço persistente.

A função abaixo chama o endpoint interno compatível com o contrato `CompletionRequest` do Gateway e imprime status e corpo:

```sh
gateway_call() {
  docker compose exec -T -e DEMO_GATEWAY_KEY="$1" app python -c '
import os, httpx
response = httpx.post(
    "http://gateway:8081/v1/completions",
    headers={"Authorization": "Bearer " + os.environ["DEMO_GATEWAY_KEY"]},
    json={"capability": "ticket.classify", "task": "classify",
          "content": "Pedido de teste de governança", "max_output_tokens": 2000},
)
print(f"HTTP {response.status_code}: {response.text}")
'
}
```

**Provar o limite de orçamento:** a chave tem teto de US$ 0,000001. Limpe o registro de chamadas do provider fake, faça uma chamada e confira que a resposta é HTTP 429 e `/admin/calls` continua sem chamada upstream:

```sh
curl -sS -X POST http://localhost:8090/admin/reset
gateway_call sk-helpdesk-budget-demo-0001
curl -sS http://localhost:8090/admin/calls
```

**Provar o limite de taxa:** essa chave permite uma requisição por minuto. Se já foi usada na janela atual, espere 61 segundos antes do teste. Após o reset do histórico fake, a primeira chamada deve ser aceita; a segunda, ainda dentro da mesma janela de 60 segundos, deve retornar HTTP 429. Consulte o registro antes e depois para confirmar que a recusada não chegou ao provider:

```sh
curl -sS -X POST http://localhost:8090/admin/reset
gateway_call sk-helpdesk-rate-demo-0001
curl -sS http://localhost:8090/admin/calls
gateway_call sk-helpdesk-rate-demo-0001
curl -sS http://localhost:8090/admin/calls
```

`/admin/reset` e `/admin/calls` pertencem ao provider fake publicado em `localhost:8090`; resetar esse histórico não apaga o ledger de orçamento/taxa do Redis. A chave de aplicação está configurada com US$ 10,00 e 600 req/min. Preços, reservas, liquidação e os limites locais estão em [`gateway/config.yaml`](gateway/config.yaml) e [ADR 0006](docs/adr/0006-governanca-de-chaves-orcamentos-e-limites.md).

## Mapa de decisões

| ADR | Nível | Decisão resumida |
|---|---|---|
| [0001 — Não inferir estabilidade pela métrica da zona de dor](docs/adr/0001-nao-inferir-estabilidade-zona-dor.md) | Software | Aplica a definição estrita da métrica sem exceções para declarar o critério atendido. |
| [0002 — Resiliência do Gateway e limite do fallback SSE](docs/adr/0002-gateway-resiliencia-fallback-sse.md) | Software | Define destinos, retries/timeouts, ausência de fallback `mini` e o ponto após o qual SSE falha in-band sem trocar de provider. |
| [0003 — Relatórios assíncronos com Redis e worker](docs/adr/0003-relatorios-assincronos-redis-worker.md) | Software | Separa aceite do cálculo F3 com Redis/worker e explicita at-least-once, limites e lacunas de durabilidade. |
| [0004 — Política corporativa e escopo do piloto simulado](docs/adr/0004-politica-corporativa-escopo-piloto-simulado.md) | Corporativa | Mantém a decisão de aceitação do piloto corporativa e não a infere dos testes locais. |
| [0005 — Gateway self-hosted e capacidades](docs/adr/0005-gateway-self-hosted-e-capacidades.md) | Solução | Centraliza a integração/credenciais de providers no Gateway e roteia por capabilities lógicas. |
| [0006 — Governança de chaves, orçamentos e limites](docs/adr/0006-governanca-de-chaves-orcamentos-e-limites.md) | Solução | Demonstra orçamento e taxa por chave no Gateway; os valores locais não são política de produção. |
| [0007 — Modo de execução das features](docs/adr/0007-modo-de-execucao-das-features.md) | Software | Escolhe JSON síncrono para F1/F4, SSE para F2 e Request-Reply assíncrono para F3. |

## Contexto

### O que o repositório base traz

- `provider-fake/` (não alterar): o provider simulado, em container, exposto em `http://localhost:8090` (dentro do compose, `http://provider-fake:8090`). Documentação completa em `provider-fake/README.md`.
- `app/` (entregue; é o que você evolui): a aplicação do helpdesk, descrita em A aplicação existente.
- `edge/` (não alterar): a borda, um nginx que representa o proxy reverso da empresa. Ele é a porta de entrada oficial do helpdesk em `http://localhost:8000` e encaminha tudo para `http://app:8080`. O avaliador usa sempre a borda.
- `data/tickets.jsonl` (não alterar): 5.000 tickets de agosto de 2026, um JSON por linha, com os campos `id`, `created_at`, `customer_id` e `text`.
- `docs/adr/0000-template.md`: um template de ADR, que você pode seguir ou substituir.
- `compose.yaml` e `.env.example`: a base que você estende. As chaves dos providers estão no `.env.example` e chegam hoje à aplicação por `env_file`.

### O provider simulado

Ele imita dois providers distintos, cada um com seu formato nativo:

| Provider | Base URL (dentro do compose) | Formato | Autenticação | Modelos |
|---|---|---|---|---|
| `openai` | `http://provider-fake:8090/openai/v1` | Chat Completions (`/chat/completions`) | `Authorization: Bearer <FAKE_OPENAI_KEY>` | `gpt-fake-large`, `gpt-fake-mini` |
| `anthropic` | `http://provider-fake:8090/anthropic` | Messages (`/v1/messages`) | `x-api-key: <FAKE_ANTHROPIC_KEY>` | `claude-fake-large`, `claude-fake-mini` |

Os SDKs oficiais das duas empresas funcionam contra ele apontando a base URL. Os dois formatos suportam streaming (SSE) no padrão de cada provider. As chaves aceitas estão no `.env.example`.

O que você precisa saber para o desafio (o resto está no README do provider):

- O modelo simulado entende quatro tarefas. A primeira linha da mensagem do usuário deve ser `TASK: classify`, `TASK: suggest`, `TASK: topics` ou `TASK: extract`, seguida do conteúdo. O formato exato de entrada e saída de cada tarefa está no README do provider. O texto do prompt não é avaliado.
- Os modelos `large` dos dois providers são equivalentes entre si. Os modelos `mini` são mais rápidos e baratos, e piores: a diferença de qualidade aparece de forma concreta em pelo menos uma das tarefas. Descobrir qual e o quanto importa é parte do desafio.
- Cada modelo tem janela de contexto, preço por token, tempo até o primeiro token e velocidade de geração declarados no README do provider. A resposta traz `usage` com os tokens consumidos.
- Endpoints de administração controlam o comportamento e registram tudo:

```
POST /admin/failures   {"provider": "openai", "model": "gpt-fake-large", "mode": "error_500"}
                       mode: normal | error_500 | error_429 | timeout | slow | midstream_error
                       "model" é opcional; sem ele, vale para o provider inteiro
GET  /admin/calls      últimas chamadas recebidas: provider, model, task, stream, status, tokens, duração
POST /admin/reset      volta tudo ao modo normal e limpa o registro de chamadas
```

O `/admin/calls` é o instrumento de prova do desafio: é por ele que o avaliador confirma para qual provider e modelo cada requisição foi de fato, quantas tentativas aconteceram e se uma chamada recusada chegou ou não ao provider.

### A aplicação existente

Python 3.12 com FastAPI e os SDKs oficiais `openai` e `anthropic`. O código fica em `app/helpdesk/`:

- `main.py`: as rotas HTTP das quatro features e o `GET /health`
- `schemas.py`: os tipos de entrada e saída (pydantic)
- `config.py`: credenciais dos providers, base URLs, nomes dos modelos físicos de cada feature e parâmetros do relatório
- `llm.py`: um cliente de SDK por provider e as funções `call_openai` e `call_anthropic`
- `classification.py`, `suggestion.py`, `extraction.py` e `report.py`: uma feature cada
- `tickets.py`: a leitura de `data/tickets.jsonl`, montado no container em `/data`

F1 e F4 usam o provider `openai`; F2 e F3 usam o `anthropic`, cada um no seu formato nativo. A F3 divide os tickets do período em lotes de 150 e chama o modelo para cada lote, um depois do outro, porque o período inteiro não cabe na janela de contexto. Nenhuma chamada tem timeout ou política de retry configurados: valem os padrões dos SDKs.

### O contrato do helpdesk

A aplicação escuta em `8080` dentro do compose, como serviço `app`. As quatro features são fixas no que recebem e no resultado que produzem. Na aplicação recebida, as quatro respondem de forma síncrona, com o resultado no corpo da resposta. A forma de entrega (síncrono, streaming ou assíncrono) é o que pode mudar na `main` (requisito 6).

| Feature | Rota | Entrada | Resultado | Características do negócio |
|---|---|---|---|---|
| F1 Classificar ticket | `POST /tickets/classification` | `{"ticket_id", "text"}` | `{"ticket_id", "category", "priority"}` | Roda na abertura do ticket, com o cliente esperando a confirmação na tela. Saída curta, de valores fixos. |
| F2 Sugerir resposta | `POST /tickets/reply-suggestion` | `{"ticket_id", "text"}` | `{"ticket_id", "suggestion"}` | O atendente está olhando a tela e começa a ler e editar assim que o texto aparece. Saída longa. |
| F3 Relatório de temas | `POST /reports/topics` | `{"start": "2026-08-01", "end": "2026-08-31"}` | `{"start", "end", "total_tickets", "topics": [{"topic", "count", "examples": [ids]}]}` | Lê os tickets do período em `data/tickets.jsonl`. O mês inteiro são 5.000 tickets. Quem pede é um painel interno no navegador, que não expõe callback. Ninguém fica esperando olhando para ele. |
| F4 Extrair dados do pedido | `POST /tickets/extraction` | `{"ticket_id", "text"}` | `{"ticket_id", "order_number", "product"}` | Alimenta uma automação de troca e devolução sem revisão humana. Um campo errado gera uma troca errada, que custa frete, estoque e cliente. |

Valores permitidos: `category` em `delivery`, `payment`, `exchange_return`, `product_defect`, `other`; `priority` em `low`, `medium`, `high`; `order_number` no formato `#` seguido de 6 dígitos, ou `null` quando o ticket não cita pedido; `product` texto ou `null`.

A aplicação também expõe `GET /health`, que responde `200`.

### Fricções propositais

São situações intencionais. Cada uma tem uma pista.

- A borda tem paciência limitada. Ela encerra a requisição com `504` quando a aplicação passa 30 segundos sem enviar nenhum byte. Pista: em uma cadeia de proxies, o timeout mais curto vence, e normalmente não é o seu. Leia `edge/nginx.conf`.
- Desistir não é cancelar. Quando a borda devolve `504`, a aplicação recebida continua trabalhando. Pista: peça o relatório do mês, espere o `504` e acompanhe o `/admin/calls` pelos minutos seguintes. Quem está pagando por esses tokens?
- Os padrões dos SDKs não foram pensados para o seu orçamento de latência. Pista: descubra qual é o timeout e quantos retries os SDKs `openai` e `anthropic` fazem por padrão, e compare com os 30 segundos da borda.
- O modelo barato não é tão bom. Pista: antes de decidir onde aceitar um fallback com modelo fraco, chame cada tarefa nos dois tamanhos e compare as saídas.

## Tecnologias obrigatórias

- Docker e Docker Compose v2
- Git, com as tags exigidas publicadas no fork (`git push --tags`)
- Um AI Gateway self-hosted rodando como serviço `gateway` no compose. O LiteLLM Proxy, visto no curso, é a sugestão; qualquer outro vale se entregar as capacidades do requisito 5. Gateways SaaS não são aceitos, porque o avaliador precisa subir tudo localmente.
- A aplicação continua em Python 3.12 com FastAPI. Biblioteca de testes e ferramenta de medição à sua escolha.

É proibido alterar `provider-fake/`, `edge/` e `data/`.

## Requisitos

Cada requisito está amarrado a um conceito dos módulos 01 a 04. Leia o porquê antes da tarefa: é ele que diz se você resolveu de verdade ou só cumpriu tabela.

### 1. Conhecer a aplicação recebida

Por quê. Não dá para afirmar que uma arquitetura melhorou sem um ponto de partida medido, e não dá para decidir nada sem entender onde a dor mora. O cenário descreve quatro dores; antes de mexer em qualquer linha, você as reproduz e as transforma em fatos observáveis. É desse diagnóstico que os seus ADRs vão partir.

Tarefa.

- Suba o ambiente e exercite as 4 features pela borda (`localhost:8000`)
- Reproduza as quatro dores do cenário, usando os modos de falha do provider simulado quando for o caso: o relatório do mês não chega; a sugestão de resposta deixa o atendente esperando sem ver nada; com um provider fora do ar ou travado, parte do helpdesk para; trocar o modelo de uma feature exige mudar código e reconstruir a aplicação
- Registre o diagnóstico na seção "Diagnóstico da v1" do README: para cada dor, o comando executado, o que foi observado (status, tempo, registros de `/admin/calls`) e em qual trecho de `app/` a causa está
- Não altere `app/` nesta etapa. A única exceção é demonstrar a dor da troca de modelo: você pode alterar `app/` temporariamente para isso, desde que desfaça a alteração antes da tag `v1-coupled`.

### 2. Testes de caracterização

Por quê. Refatoração é mudança de estrutura sem mudança de comportamento; se o comportamento mudou, foi reescrita disfarçada. Os testes de caracterização (Feathers) fixam o que o sistema faz hoje e são a rede de segurança que permite entregar a refatoração a um agente de IA sem medo.

Tarefa.

- Escreva, em `tests/characterization/`, uma suíte que exercita as 4 features pela API HTTP e fixa o comportamento observado da `v1-coupled`, incluindo pelo menos um caso de erro de entrada por feature. A suíte fixa o corpo das respostas (campos e valores), não só o status HTTP.
- A suíte roda com um único comando documentado no README, contra a aplicação no compose
- Quando a suíte passar contra a aplicação recebida, marque o commit com a tag `v1-coupled`. Nesse commit, `app/` é exatamente o do repositório base.
- A suíte é a mesma nas tags `v1-coupled` e `v2-decoupled` e passa nas duas. Na `main`, ela pode ser atualizada para o contrato novo das features que mudaram de modo de execução (requisito 6); a igualdade é exigida só entre as duas tags.

### 3. Medir antes de mexer

Por quê. Sem número, "isso está acoplado demais" é opinião, e a discussão vira preferência pessoal. O módulo 02 transforma opinião em medida com a Main Sequence: cada componente vira um ponto no gráfico A × I, e a refatoração ganha um critério de pronto observável.

Tarefa.

- Escreva (ou adapte) um script em `metrics/` que recebe o caminho do código a medir (a pasta `app/helpdesk/` de qualquer checkout) e calcula, por componente, Ca, Ce, I, A e D segundo a régua abaixo
- O script grava `metrics/results/<name>.csv` com o cabeçalho exato `component,ca,ce,i,a,d` e um gráfico A × I com a Main Sequence traçada
- A régua é fixa, para que as medições de todos sejam comparáveis: componente é cada módulo `.py` de `app/helpdesk/`, incluindo subpastas, identificado pelo caminho com pontos (ex.: `adapters.gateway`), exceto os `__init__.py`; uma dependência é um import, relativo ou absoluto, que resolve para outro componente (ex.: `from ..ports import Gateway` ou `from helpdesk import config`); bibliotecas externas e da biblioteca padrão não contam; Ca é quantos componentes importam este, Ce é quantos este importa; I = Ce / (Ce + Ca), ou 0 quando os dois são zero; A é o número de classes abstratas (que herdam de `typing.Protocol` ou `abc.ABC`) dividido pelo total de classes do módulo, ou 0 quando o módulo não tem classes; D = |A + I - 1|; valores arredondados para 2 casas.
- Componentes concretos que quase nunca mudam (ex.: tipos de valor do domínio) caem na zona de dor pela fórmula sem serem um problema real. Se for o caso, declare-os no ADR da métrica como estáveis por natureza, com justificativa. É uma leitura crítica da métrica, não uma brecha: o componente que chama o gateway e os componentes das features não entram nessa lista.
- Meça a `v1-coupled` e versione o resultado (`metrics/results/v1-coupled.csv` e o gráfico). O script nasce depois da tag: para medir uma tag, rode o script da sua branch sobre um checkout dela (ex.: `git worktree add ../v1 v1-coupled`).

### 4. Planejar, pilotar e refatorar com agente (tag `v2-decoupled`)

Por quê. O agente de IA é persuasivo, mas não é confiável para avaliar o próprio trabalho. O ciclo do módulo 02 resolve isso casando o agente, que não é determinístico, com testes e métrica, que são. E o primeiro plano quase nunca sobrevive ao contato com a medição: por isso existe piloto antes de escalar.

Tarefa.

- Escreva `docs/refactoring-plan.md` com os componentes-alvo, a estratégia para cada um (aumentar A, reduzir Ca, inverter a dependência, compor em vez de herdar) e o critério de pronto baseado na métrica
- Execute um piloto em um único componente antes de escalar, e registre no plano a medição antes e depois do piloto
- Registre no plano pelo menos uma revisão (o que mudou do plano original e por quê, com base no que o piloto ou a medição mostrou)
- Faça a refatoração com um agente de IA de sua escolha. Registre no plano como foi o handoff: o que você entregou ao agente, como a métrica e os testes foram usados para aceitar ou rejeitar o que ele produziu.
- Coloque o gateway na frente dos providers nesta etapa. O mínimo exigido na `v2-decoupled` é: a aplicação chama os modelos só pelo gateway, usando nomes lógicos e uma chave do próprio gateway, sem as chaves dos providers. Governança, resiliência e fallback (requisito 5) podem entrar depois da tag.
- Nesta tag, o comportamento externo não muda: mesmas rotas, mesmos modos de resposta, suíte de caracterização passando sem alteração. Mantenha um modelo `large` por trás de cada capacidade: os dois `large` são equivalentes e dão a mesma saída, mas um `mini` muda as saídas que a suíte fixou.
- Meça com o mesmo script e versione `metrics/results/v2-decoupled.csv` e o gráfico
- Marque o commit com a tag `v2-decoupled`

### 5. O AI Gateway

Por quê. Na `v1`, a aplicação depende de detalhes concretos e voláteis: o provider, o nome do modelo, o formato da API, a credencial. É acoplamento no sentido exato do módulo 02, e o gateway é a inversão de dependência aplicada à IA: a aplicação passa a pedir uma capacidade, e quem decide o modelo físico é a infraestrutura. Credencial, custo, limites e resiliência saem de cada serviço e vão para um lugar só.

Tarefa. O gateway roda como serviço `gateway` no compose, com a configuração versionada em `gateway/`, e entrega:

- Capacidades lógicas: a aplicação só conhece nomes lógicos definidos por você. Nenhum nome de modelo físico (`gpt-fake-*`, `claude-fake-*`) aparece em `app/`.
- Credenciais fora da aplicação: as chaves dos providers vivem só no gateway. A aplicação usa uma chave do próprio gateway (virtual key ou equivalente).
- Troca de modelo por configuração: mudar o modelo físico por trás de uma capacidade exige alterar só a configuração do gateway e reiniciar só o gateway. A aplicação não é reconstruída nem reiniciada.
- Governança mínima: pelo menos uma chave com orçamento (budget) e uma com limite de requisições. Uma requisição fora do limite é recusada pelo gateway antes de chegar ao provider.
- Resiliência: timeout explícito, retry limitado e com backoff para falhas transitórias, e fallback técnico para um destino equivalente em outro provider, para toda capacidade. O número máximo de tentativas por destino (primário, fallback técnico e, se houver, modelo fraco) é declarado no README.
- Fallback com modelo fraco: decidido feature por feature. Para cada feature, você decide se, sem nenhum modelo `large` disponível, vale responder com um `mini` ou falhar explicitamente. Essa decisão é de produto, não só de infra, e precisa estar no ADR com a evidência que a sustenta.

Cada mecanismo pode morar no gateway ou na aplicação, desde que o efeito observável aconteça e o ADR diga onde ele está.

Pistas de ferramenta, para não perder tempo com o que não é arquitetura: gateways que oferecem chaves virtuais e orçamento costumam precisar de um banco de dados, e as chaves precisam ser criadas sem passo manual; o gateway pode não conhecer o preço dos modelos simulados e, nesse caso, calcula custo zero e o orçamento nunca estoura (os preços estão no README do provider); e retries configurados em mais de um lugar (SDK, gateway, aplicação) se multiplicam, o que o `/admin/calls` mostra na hora.

### 6. Decidir o fluxo de cada feature (`main`)

Por quê. Uma chamada a LLM não se comporta como uma chamada HTTP comum: demora segundos, custa por token, chega aos poucos e prende conexões. Escolher entre síncrono, streaming e assíncrono é decisão arquitetural, e a pergunta certa não é "qual adotar", é "qual para cada caso de uso". Cada escolha tem custo: o assíncrono ganha capacidade e paga com estado distribuído e peças a operar.

Tarefa.

- Para cada feature, decida o modo de execução a partir das características do contrato e registre as quatro decisões num único ADR de execução, com uma seção por feature e a pergunta da árvore de decisão que sustentou cada uma ("alguém está esperando agora?", "cabe no orçamento de latência?", "é consumível aos poucos?")
- Meça a `main` com o mesmo script e versione `metrics/results/main.csv` e o gráfico

A versão final precisa cumprir os requisitos de experiência abaixo, medidos sempre pela borda (`localhost:8000`). Os limites de tempo valem com o provider simulado no modo normal, salvo quando o item diz outra coisa.

- F1 entrega o resultado completo em até 3 s
- F2 mostra o primeiro trecho do texto da sugestão em até 1,5 s, e o texto continua chegando até completar
- F3 aceita o pedido do mês inteiro (`2026-08-01` a `2026-08-31`) respondendo em até 1 s, e o relatório completo, cobrindo os 5.000 tickets, fica disponível depois para quem pediu
- Nenhuma requisição, de nenhuma feature, termina em `504` da borda, inclusive nos cenários de falha do provider descritos nos critérios
- Se usar streaming: `Content-Type: text/event-stream`, e um erro no meio do stream chega ao cliente como evento `error` dentro do próprio stream, no formato de Contratos sugeridos (o status HTTP já foi enviado). O modo `midstream_error` do provider simulado provoca exatamente essa falha.
- Se usar Asynchronous Request-Reply: `202 Accepted` com os headers `Location` e `Retry-After`; a URL de status responde `200` com o estado (`pending`, `running` ou `failed`, este com o motivo) enquanto a tarefa não termina com sucesso, e `303 See Other` apontando para o resultado quando ela chega a `done`. Uma tarefa que não consegue terminar chega a `failed` em até 60 s e nunca fica presa em `running`.
- Qualquer feature síncrona tem timeout explícito, e nenhuma fica pendurada quando o provider trava: responde com sucesso (via fallback) ou com erro explícito em até 15 s

A mudança de modo de resposta é uma evolução deliberada do contrato, e por isso acontece depois da tag `v2-decoupled`. Atualize (ou complemente) os testes na `main` para o novo contrato. A suíte de caracterização nas tags continua sendo o registro do comportamento antigo.

### 7. Decisões nos três níveis

Por quê. O mesmo termo "arquiteto" muda de significado conforme o nível: corporativa decide qual problema resolver, solução decide como resolver e software decide como construir. Decisões de IA caem nos três, e localizar cada uma no nível certo diz quem precisa participar dela e quanto tempo ela deve durar.

Tarefa.

- Registre as decisões em `docs/adr/`, um arquivo por decisão, com contexto, opções consideradas, decisão e consequências. Cada ADR tem uma linha `Nível: corporativa`, `Nível: solução` ou `Nível: software`.
- Os ADRs cobrem no mínimo: a escolha e a posição do gateway; as capacidades lógicas e o mapeamento para modelos físicos; o modo de execução, num ADR único com uma seção por feature; a política de fallback (técnico e com modelo fraco), que pode ser um ADR único com uma seção por feature; a governança de chaves, orçamentos e limites; a leitura da métrica, com as exceções declaradas (se houver)
- Há pelo menos uma decisão em cada um dos três níveis (ex.: uma política de quais providers a empresa aceita, ou um teto de gasto mensal com IA, cabe no nível corporativo)

Mapa das decisões registradas (o ADR 0004 declara explicitamente que sua decisão corporativa se limita a este desafio, sem representar política geral da empresa):

| Tema mínimo do requisito 7 | ADR |
|---|---|
| Fronteira corporativa do piloto | [0004 — escopo do piloto simulado](docs/adr/0004-politica-corporativa-escopo-piloto-simulado.md) |
| Posição do gateway e mapeamento de capabilities para modelos físicos | [0005 — gateway self-hosted e capabilities](docs/adr/0005-gateway-self-hosted-e-capacidades.md) |
| Execução, em um ADR único com seções F1–F4 | [0007 — modo de execução das features](docs/adr/0007-modo-de-execucao-das-features.md) |
| Fallback técnico e decisão por feature sobre `mini` | [0002 — resiliência e fallback](docs/adr/0002-gateway-resiliencia-fallback-sse.md) |
| Chaves, orçamentos e limites | [0006 — governança no gateway](docs/adr/0006-governanca-de-chaves-orcamentos-e-limites.md) |
| Leitura da métrica e exceções | [0001 — interpretação da zona de dor](docs/adr/0001-nao-inferir-estabilidade-zona-dor.md) |
| Justificativa do Redis e do worker de F3 | [0003 — relatório assíncrono](docs/adr/0003-relatorios-assincronos-redis-worker.md) |

O ADR 0004 registra uma decisão corporativa restrita ao escopo local do desafio; os ADRs 0005 e 0006 registram decisões de solução; os ADRs 0001, 0002, 0003 e 0007 registram decisões de software. Os limites locais e evidências do provider simulado não são políticas de produção.

## Restrições (não negociáveis)

- `provider-fake/`, `edge/` e `data/` não são alterados. As fricções são resolvidas na sua aplicação, no seu gateway ou no seu compose.
- Na `v2-decoupled` e na `main`, toda chamada a modelo passa pelo gateway. O código em `app/` não chama o `provider-fake` diretamente. Os testes podem usar os endpoints `/admin`.
- Na `v2-decoupled` e na `main`, as chaves `FAKE_OPENAI_KEY` e `FAKE_ANTHROPIC_KEY` não aparecem em `app/` nem no ambiente do serviço `app`.
- A refatoração evolui o código de `app/`. Reescrever a aplicação do zero, ou em outra linguagem, descaracteriza a entrega.
- A régua da métrica é a do requisito 3, nas três medições. Um script que mede com outra régua invalida a comparação.
- O fluxo do avaliador não depende de provider real nem de qualquer serviço externo além das imagens públicas usadas no compose.
- Cada serviço que você adicionar ao compose além de `app` e `gateway` (fila, banco, worker) precisa de um ADR que justifique sua existência a partir de um requisito.
- Se encontrar uma limitação real na ferramenta de gateway escolhida, documente-a no ADR e resolva na aplicação em vez de desistir do efeito exigido.

## Fora de escopo

- Cache de qualquer tipo, RAG, observabilidade além de logs, evals de qualidade e segurança (prompt injection, guardrails). São temas dos módulos seguintes e do próximo desafio.
- Qualidade do texto gerado e escrita de prompts. O provider é simulado; o texto do prompt não é avaliado.
- Autenticação dos usuários do helpdesk, frontend e deploy em nuvem.
- Sobreviver a um reinício da aplicação com tarefas assíncronas em andamento. Se você persistir estado, ótimo, mas não é cobrado.
- Cancelar a geração no provider quando o cliente fecha a conexão de streaming.
- Batch API real dos providers. O provider simulado não a implementa.
- Deduplicar pedidos repetidos de relatório para o mesmo período.
- Circuit breaker. Timeout, retry e fallback são exigidos; circuit breaker não é cobrado.

## Contratos sugeridos

Os exemplos abaixo são o formato de referência de cada modo e a base dos critérios. Siga-os; se precisar de algum campo adicional, documente no README.

Síncrono:

```
POST /tickets/classification
{"ticket_id": "TK-00042", "text": "Meu pedido #481516 não chegou e já passou do prazo, urgente"}

200 OK
{"ticket_id": "TK-00042", "category": "delivery", "priority": "high"}
```

Streaming:

```
POST /tickets/reply-suggestion
{"ticket_id": "TK-00042", "text": "Meu pedido #481516 não chegou e já passou do prazo, urgente"}

200 OK
Content-Type: text/event-stream

data: {"chunk": "Olá! Sinto muito pelo atraso"}
data: {"chunk": " na entrega do seu pedido"}
...
event: end
data: {"ticket_id": "TK-00042"}
```

Falha no meio do stream (o status `200` já foi enviado; o stream termina logo depois do evento):

```
data: {"chunk": "Olá! Sinto muito pelo atraso"}
...
event: error
data: {"ticket_id": "TK-00042", "message": "A geração foi interrompida"}
```

Assíncrono:

```
POST /reports/topics
{"start": "2026-08-01", "end": "2026-08-31"}

202 Accepted
Location: /reports/topics/status/7f3a
Retry-After: 5

GET /reports/topics/status/7f3a
200 OK   {"state": "running", "progress": "1800/5000"}

GET /reports/topics/status/7f3a
303 See Other
Location: /reports/topics/7f3a

GET /reports/topics/7f3a
200 OK   {"start": "2026-08-01", "end": "2026-08-31", "total_tickets": 5000, "topics": [...]}
```

## Critérios de Aceite

A entrega é avaliada contra os critérios abaixo. Todos são obrigatórios.

Diagnóstico e caracterização

☑ A seção "Diagnóstico da v1" do README registra as quatro dores do cenário, cada uma com o comando executado, o resultado observado e o trecho de `app/` onde está a causa
☑ A tag `v1-coupled` existe no fork, e nela `app/` é idêntico ao do repositório base
☑ A suíte de caracterização fixa o corpo das respostas das 4 features (não só o status), roda com o comando documentado e passa na `v1-coupled` e na `v2-decoupled`
☑ `git diff v1-coupled v2-decoupled -- tests/characterization/` não mostra diferença

Métrica de acoplamento

☑ `metrics/results/` contém, para `v1-coupled`, `v2-decoupled` e `main`, um CSV com o cabeçalho `component,ca,ce,i,a,d` e um gráfico A × I com a Main Sequence
☑ Rodar o script da `main` sobre um checkout da `v1-coupled` reproduz o CSV versionado para essa tag
☑ Os CSVs seguem a régua do requisito 3, e a medição da `v1-coupled` bate com a recalculada pelo avaliador
☑ Na `main`, nenhum componente está na zona de dor (ao mesmo tempo A < 0,5, I < 0,5 e D ≥ 0,5), exceto os declarados no ADR da métrica como estáveis por natureza, com justificativa; o componente que chama o gateway e os componentes das features não podem ser exceção
☑ Na `main`, o código que chama o gateway (SDK ou cliente HTTP) fica em um único componente de `app/`, identificado no README, e nenhum componente de feature o importa; só o ponto de composição da aplicação (onde os componentes são montados, ex.: `main.py`) pode depender dele

Plano e refatoração

☑ `docs/refactoring-plan.md` contém os componentes-alvo, a estratégia de cada um, o critério de pronto, o piloto com medição antes e depois, pelo menos uma revisão justificada e o registro do handoff para o agente
☑ A tag `v2-decoupled` existe, e nela a aplicação já chama os modelos exclusivamente pelo gateway

Gateway

☑ `grep -rE "gpt-fake|claude-fake" app/` não retorna nada na `main`
☑ `grep -rE "FAKE_OPENAI_KEY|FAKE_ANTHROPIC_KEY|sk-fake-openai|sk-ant-fake" app/` não retorna nada, `docker compose exec app env` não contém as chaves dos providers, e a definição do serviço `app` em `docker compose config` não recebe essas chaves por variável, `env_file` ou arquivo montado
☑ Seguindo o README, trocar o modelo físico de uma capacidade exige alterar só a configuração do gateway e reiniciar só o serviço `gateway`; a próxima chamada aparece em `/admin/calls` com o novo modelo, e o serviço `app` não foi reiniciado
☑ O roteiro de governança do README, executado como descrito, mostra uma requisição recusada por orçamento e outra recusada por limite de requisições, e o número de chamadas em `/admin/calls` não aumenta com as requisições recusadas
☑ Com o provider primário de uma capacidade em `error_500`, a feature correspondente responde com sucesso, e `/admin/calls` mostra as tentativas no primário (no máximo o número declarado no README) seguidas do sucesso no destino equivalente do outro provider
☑ Com os dois modelos `large` em `error_500`, cada uma das 4 features se comporta exatamente como declarado na tabela de fallback do README

Fluxos de chamada (medidos pela borda, `localhost:8000`)

☑ F1 entrega o resultado completo em até 3 s
☑ `curl -N` na F2 mostra o primeiro trecho do texto em até 1,5 s, e o primeiro trecho chega antes da metade do tempo total da resposta
☑ O pedido da F3 para `2026-08-01` a `2026-08-31` responde em até 1 s, e o relatório obtido depois tem `total_tickets` igual a 5000, com as chamadas da tarefa `topics` que o produziram registradas em `/admin/calls`
☑ Com os dois providers inteiros em `error_500`, um novo pedido de relatório da F3 chega a um estado de falha visível ao cliente, com motivo, em até 60 s
☑ Com o provider primário da F1 em `timeout`, a F1 responde (com sucesso via fallback ou com erro explícito) em até 15 s
☑ Nenhuma das verificações acima produz `504` da borda
☑ Cada modo usado segue o contrato do padrão descrito no requisito 6; se a F2 usa streaming, com o provider primário dela em `midstream_error` o cliente recebe um evento `error` no formato de Contratos sugeridos

Decisões

☑ `docs/adr/` contém os ADRs mínimos listados no requisito 7, cada um com a linha `Nível:` preenchida
☑ Existe pelo menos um ADR em cada nível (corporativa, solução e software)
☑ O ADR de fallback traz, para cada feature, a decisão sobre o modelo fraco e a evidência observada no provider simulado que a sustenta
☑ O ADR de execução tem uma seção por feature, cada uma citando as características do contrato que levaram à decisão, e o comportamento implementado bate com ele

README e consistência geral

☑ O README contém todas as seções listadas em Entregável
☑ `cp .env.example .env && docker compose up -d --build --wait` na `main` sobe tudo, e `curl -s localhost:8000/health` logo em seguida retorna 200, sem passos manuais adicionais
☑ `provider-fake/`, `edge/` e `data/` não foram alterados
☑ Todo serviço do compose além de `provider-fake`, `edge`, `app` e `gateway` tem um ADR que o justifica a partir de um requisito

## Estrutura obrigatória do entregável

```
.
├── README.md                      (substituído pelo aluno)
├── compose.yaml                   (você estende)
├── .env.example                   (você estende)
├── provider-fake/                 (não alterar)
├── edge/                          (não alterar)
├── data/
│   └── tickets.jsonl              (não alterar)
├── app/                           (entregue; você evolui) a aplicação do helpdesk
├── gateway/                       (você cria) configuração do gateway
├── tests/
│   └── characterization/          (você cria)
├── metrics/                       (você cria) o script
│   └── results/                   v1-coupled, v2-decoupled e main (CSV + gráfico)
└── docs/
    ├── refactoring-plan.md        (você cria)
    └── adr/                       (você cria) um arquivo por decisão
```

Outros arquivos que sua solução precisar (Dockerfiles, scripts, testes da `main`, serviços extras como fila ou banco) podem ficar onde fizer sentido, desde que sejam declarados no compose e no README.

## Entregável

Você entrega um link: o seu fork público no GitHub, com a versão final na branch `main` e as tags `v1-coupled` e `v2-decoupled` publicadas. As tags marcam estados reais da evolução: uma tag sobre um commit que não cumpre o que o requisito dela exige não é aceita. Dentro do fork, a entrega tem quatro partes.

As decisões (documentos):

- `README.md` com o diagnóstico da aplicação recebida e as tabelas das suas decisões (seções obrigatórias listadas abaixo)
- `docs/adr/`: um arquivo por decisão, cada um marcado com o nível (corporativa, solução ou software)
- `docs/refactoring-plan.md`: o plano, o piloto, a revisão do plano e o registro do handoff para o agente de IA

As provas (medições):

- `metrics/`: o script que mede o acoplamento e os resultados das três versões (CSV e gráfico A × I)

A execução (código e configuração):

- `app/`: a aplicação recebida, refatorada, chamando os modelos só pelo gateway e entregando cada feature no modo que você decidiu
- `gateway/`: a configuração do gateway (capacidades, fallback, chaves, orçamentos e limites)
- `compose.yaml`: sobe tudo com um único comando
- `tests/characterization/`: os testes que garantem que a refatoração não mudou o comportamento

Os marcos no git:

- tag `v1-coupled`: a aplicação como você recebeu, mais a suíte de caracterização
- tag `v2-decoupled`: a aplicação refatorada, já atrás do gateway, com o mesmo comportamento
- branch `main`: a versão final, com o modo de execução de cada feature decidido

Como a entrega é avaliada: o corretor clona o seu fork, sobe o ambiente com um comando e provoca situações pelo provider simulado. Ele derruba um provider, derruba os modelos bons, troca um modelo e estoura um orçamento, e em cada caso confere se o sistema faz exatamente o que os seus ADRs e o seu README dizem. Em resumo: você entrega as decisões, a prova de que elas funcionam e o código que as executa.

Seções obrigatórias do README:

- Visão geral: a solução em 1 a 2 parágrafos, incluindo como o sistema se comporta quando um provider cai
- Diagnóstico da v1: as quatro dores reproduzidas, com comando, resultado observado e causa no código
- Como rodar: subida, testes de caracterização e script de métrica, com os comandos exatos
- Métrica: a leitura dos três gráficos (o que saiu de onde, e por quê) e as exceções declaradas
- Tabela de capacidades: capacidade lógica, feature que a usa, modelo primário, fallback técnico, política com modelo fraco e número máximo de tentativas por destino
- Tabela de fallback: para cada feature, o que acontece quando não há modelo `large` disponível (qual resposta, qual status)
- Fluxos: para cada feature, o modo escolhido e como consumir o resultado, com o `curl` exato
- Troca de modelo: qual arquivo alterar, o que alterar e qual comando executar
- Roteiro de governança: os comandos que demonstram a recusa por orçamento e por limite de requisições
- Mapa de decisões: tabela com cada ADR, seu nível e uma linha de resumo

## Ordem de execução sugerida

**1.** Reconhecimento: suba o ambiente, leia o README do provider simulado, leia o código de `app/` e `edge/nginx.conf`, e chame as quatro tarefas nos modelos `large` e `mini` direto no provider.

**2.** Diagnóstico: reproduza as quatro dores do cenário com os modos de falha do provider e registre o que observou e onde está a causa.

**3.** Testes de caracterização contra a aplicação recebida. Marque a tag `v1-coupled`.

**4.** Escreva o script de métrica seguindo a régua do requisito 3 e meça a `v1`.

**5.** Escreva o plano, suba o gateway e faça o piloto em um componente. Meça, revise o plano.

**6.** Escale a refatoração com o agente, sempre com testes e métrica como juízes. Meça, marque a tag `v2-decoupled`.

**7.** Configure governança e resiliência no gateway e teste cada modo de falha do provider simulado.

**8.** Decida o fluxo de cada feature, implemente, atualize os testes na `main` e meça a versão final.

**9.** Escreva os ADRs e o README. Se um ADR descreve algo que você não consegue demonstrar pelo `/admin/calls` ou pela borda, ou o ADR ou o código estão errados.

**10.** Faça a verificação final do zero: num clone limpo do seu fork, suba o ambiente seguindo apenas o seu README e percorra os critérios de aceite item a item.

## Dicas finais

O `/admin/calls` é o seu melhor amigo. Toda afirmação sobre fallback, retry, troca de modelo ou orçamento pode ser conferida nele em segundos. Se você acha que o fallback funcionou mas o registro mostra uma única chamada ao provider primário, quem respondeu não foi quem você pensa.

A régua da métrica é fixa justamente para que ninguém ajuste a medida ao resultado. Se o seu script der, para a `v1`, números diferentes dos que a definição produz à mão para dois ou três módulos, o erro está no script. E não desenhe o código em função da fórmula (ex.: um import só para tirar um módulo da zona): a métrica aponta onde olhar, e o ADR precisa explicar por que a estrutura ficou melhor.

Streaming só funciona se nada no caminho acumular a resposta. Framework, middleware de compressão, gateway e proxy podem segurar os trechos e entregar tudo de uma vez no fim; se o `curl -N` pela borda mostrar o texto chegando em bloco, procure o buffer na sua própria cadeia, peça por peça.

Streaming e assíncrono resolvem problemas diferentes. Streaming muda a espera percebida, mas a conexão continua aberta; assíncrono libera a conexão, mas cobra estado e mais peças. Se uma escolha sua resolve o requisito de experiência por acidente, o ADR vai denunciar.

Fallback com modelo fraco não é um checkbox. Antes de ligar, olhe o que o `mini` devolve em cada tarefa. A pergunta do ADR não é "o gateway consegue fazer fallback?", é "uma resposta pior é melhor que nenhuma resposta, para quem consome esta feature?".

Uma boa entrega é enxuta: cada peça existe por causa de um requisito, e cada decisão tem nome, nível, motivo e prova.
