# Diagnóstico reproduzível da arquitetura atual

Este roteiro separa fontes de evidência que não devem ser misturadas: medições da v1 acoplada, comportamento demonstrado pelo código, testes unitários e observações feitas pela borda do Compose. Os números da v1 permanecem em [v1-coupled.md](v1-coupled.md); este documento não os recalcula nem os apresenta como resultados da versão atual.

## Como interpretar as evidências

- **Histórico v1** — observação medida contra o starter não modificado, através de `http://localhost:8000`, registrada em `docs/diagnostics/v1-coupled.md`.
- **Código/configuração** — comportamento deduzido da implementação/configuração versionada; não equivale a uma medição pela borda.
- **Teste unitário** — contrato exercitado em processo isolado. Não prova que o caminho esteja selecionado pelo Compose.
- **Compose/borda** — preencher somente com HTTP real pela borda do Compose: `localhost:8000` no fluxo padrão ou uma porta exclusiva em `127.0.0.1` quando se usa override isolado. Registrar qual entrypoint/runtime foi selecionado, status, duração e `/admin/calls`; não inferir o runtime a partir de testes unitários.

## Preparar uma execução local

Em um ambiente local isolado, suba a pilha documentada no README e confirme a borda e o provider fake:

```bash
cp .env.example .env
docker compose up -d --build --wait
export EDGE_URL=http://localhost:8000
export FAKE_URL=http://localhost:8090
curl -sS -w '\nHTTP %{http_code} em %{time_total}s\n' "$EDGE_URL/health"
curl -sS "$FAKE_URL/admin/calls"
```

`POST /admin/reset` coloca os modos de falha em `normal` e apaga o histórico de chamadas. Use-o antes/depois de cada cenário somente no provider fake local: capture `/admin/calls` antes do reset final, pois o reset apaga a evidência.

```bash
curl -sS -X POST "$FAKE_URL/admin/reset"
```

A pilha precisa ser a deste checkout. Os registros de chamadas devem conter tarefas `classify`, `suggest`, `extract` ou `topics`; se houver outros tipos de tarefa/modelo, não atribua esses registros a este diagnóstico. Não execute os cenários de falha contra um provider ou serviço compartilhado.

## Runtime efetivamente selecionado

**Código/configuração do checkout atual:** `compose.yaml` inicia `helpdesk.asgi:app`. Esse runtime atende o contrato SSE da F2 e as rotas assíncronas da F3; o Compose exige Redis para a aplicação e mantém `report-worker` como serviço separado. `tests/unit/test_asgi_contracts.py` caracteriza os contratos em processo, mas não substitui uma medição pela borda.

`helpdesk.sync_runtime:app` permanece como entrada síncrona separada usada em execuções históricas. A seção 8 registra uma execução isolada cujo Compose recebeu override explícito para `helpdesk.asgi:app`; o Compose do checkout agora também seleciona ASGI, mas isso não altera a proveniência daquela execução nem transforma seus números em garantia para toda revisão. O contrato de caracterização em `tests/characterization/test_http_contracts.py` continua sendo evidência do caminho JSON síncrono e não reclassifica as comparações síncronas históricas.

| Feature | Rota pública | Capacidade lógica | Destinos configurados (primário → fallback técnico) |
|---|---|---|---|
| F1 — classificar | `POST /tickets/classification` | `ticket.classify` | `openai_large` → `anthropic_large` |
| F2 — sugerir resposta | `POST /tickets/reply-suggestion` | `ticket.suggest` | `anthropic_large` → `openai_large` |
| F3 — relatório de temas | `POST /reports/topics` | `report.topics` | `anthropic_large` → `openai_large` |
| F4 — extrair pedido | `POST /tickets/extraction` | `ticket.extract` | `openai_large` → `anthropic_large` |

Os mapeamentos e a política estão em `gateway/config.yaml`; a granularidade mista e o limite de fallback do SSE estão registrados na [proposta ADR 0002](../adr/0002-gateway-resiliencia-fallback-sse.md). A configuração declara duas tentativas por destino, backoff de 0,1 s, timeout upstream de 18 s e deadline total de 22 s. Isso limita o trabalho do Gateway abaixo do timeout de 30 s da borda, mas **não comprova** o requisito de resposta síncrona em até 15 s. A política também não demonstra, por si só, as metas de primeiro trecho da F2 ou de aceite assíncrono da F3.

A configuração também declara cotas: US$ 5 e 600 requisições/minuto para a chave de runtime da aplicação; as chaves de demonstração separadas declaram US$ 0,000001/600 req/min e US$ 5/1 req/min. O próprio arquivo informa que as chaves de demonstração não são montadas na aplicação. Na seção 8 foram exercitadas chaves de demonstração por chamadas internas do app ao gateway privado; esses resultados não demonstram o consumo ou a rejeição da chave de runtime real.

## 1. Relatório mensal e o 504 histórico

### Evidência histórica

Na v1, o relatório de um dia (2026-08-01) retornou HTTP 200 em 9,719 s, com 137 tickets e 15 grupos. O relatório mensal (2026-08-01 a 2026-08-31) recebeu HTTP 504 da borda após 29,638 s; o provider registrou quatro chamadas de `topics`, três concluídas com HTTP 200 e uma sem status final. A medição e a explicação estão em `docs/diagnostics/v1-coupled.md`.

A causa observada foi o trabalho síncrono sem bytes de resposta antes do timeout fixo de 30 s em `edge/nginx.conf`. O 504 da borda não cancela automaticamente o processamento que já está ocorrendo na aplicação; na medição histórica, a aplicação foi reiniciada para interromper o relatório em andamento. Não reproduza esse reinício como evidência de cancelamento.

### Código atual e reprodução

`app/helpdesk/report.py` processa os tickets em lotes de 150, com até oito lotes em paralelo. O Compose do checkout atual seleciona `helpdesk.asgi:app`, que contém o fluxo de job assíncrono F3; `helpdesk.sync_runtime:app` permanece como runtime síncrono separado usado em execuções históricas. Portanto, os resultados síncronos das seções 8–10 não descrevem o contrato HTTP atual do Compose. A caracterização em `tests/characterization/test_http_contracts.py` continua sendo evidência do caminho JSON síncrono e não reclassifica aquelas medições.

Para reproduzir o 504 síncrono histórico, aponte `EDGE_URL` explicitamente para uma pilha isolada com `helpdesk.sync_runtime:app` e provider fake; não use o Compose atual, que seleciona ASGI e responde ao F3 com aceite assíncrono. A chamada pode durar; o comando limita a espera do cliente a 45 s e registra status/tempo. Depois, compare o corpo e os registros do provider:

```bash
curl -sS --max-time 45 -o /tmp/helpdesk-monthly-report.json \
  -w 'HTTP %{http_code} em %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  -X POST "$EDGE_URL/reports/topics" \
  -d '{"start":"2026-08-01","end":"2026-08-31"}'
curl -sS "$FAKE_URL/admin/calls"
```

**A coleta histórica pela borda está registrada na seção 8.** A baseline imutável `v2-decoupled`, servida com o entrypoint síncrono, retornou HTTP 504 para a janela mensal; o candidato daquela coleta, executado com override ASGI, aceitou e completou a mesma janela/carga. A mudança de entrypoint impede atribuir a diferença exclusivamente à refatoração de lotes/`report`. A medição mensal de 504 na v1 acima continua sendo evidência histórica distinta; a evidência F3 mais recente está separada na seção 11.

## 2. Sugestão de resposta e espera síncrona

### Evidência histórica

Na v1, a sugestão retornou HTTP 200 após 15,849 s, sem streaming, usando `claude-fake-large`. A espera longa e a ausência de bytes intermediários foram observadas pela borda. Esse valor não é uma medição do runtime atual.

### Código atual e reprodução

O Compose do checkout atual seleciona `helpdesk.asgi:app`, que implementa SSE e as rotas assíncronas. A medição SSE da seção 8 pertence ao braço candidato isolado, que usou override explícito para esse módulo; isso é a proveniência daquela coleta, não uma afirmação sobre o entrypoint atual. Os contratos em `tests/unit/test_asgi_contracts.py` são evidência em processo, separada das medições pela borda.

```bash
curl -sS -D - -o /tmp/helpdesk-suggestion.json \
  -w '\nHTTP %{http_code} em %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  -X POST "$EDGE_URL/tickets/reply-suggestion" \
  -d '{"ticket_id":"diagnostic-suggestion","text":"Meu pedido chegou danificado e vou abrir uma reclamação no Procon."}'
curl -sS "$FAKE_URL/admin/calls"
```

Registre `Content-Type`, status, tempo total, conteúdo e se houve bytes/chunks antes da conclusão. Para observar o tempo até o primeiro byte pela borda, use também:

```bash
curl -N -sS -D - -w '\nHTTP %{http_code}; primeiro byte %{time_starttransfer}s; total %{time_total}s\n' \\
  -H 'Content-Type: application/json' \\
  -X POST "$EDGE_URL/tickets/reply-suggestion" \\
  -d '{"ticket_id":"diagnostic-suggestion","text":"Meu pedido chegou danificado e vou abrir uma reclamação no Procon."}'
```

Em uma resposta JSON síncrona, o primeiro byte tende a chegar apenas na conclusão. Para afirmar streaming, observe os eventos/chunks chegando antes da resposta final; um teste unitário do handler não basta.

## 3. Falha de provider, retry e fallback técnico

### Código/configuração e testes

O gateway centraliza a chamada física e aplica a política em `gateway/service.py`; as rotas da aplicação chamam capacidades lógicas através do adapter. Para cada capacidade, `gateway/config.yaml` lista dois destinos equivalentes, com no máximo duas tentativas por destino (até quatro tentativas no total se ambos forem esgotados). `tests/unit/test_gateway_policy.py` é evidência de política no gateway, não uma medição da borda.

A observação histórica é diferente: na v1, um `error_500` durante classificação retornou HTTP 500 em 1,438 s e o log mostrou três tentativas no `gpt-fake-large`. Esse era o comportamento do starter/SDK e não deve ser atribuído ao gateway atual.

### Reprodução local do fallback de classificação

O cenário abaixo coloca apenas o destino primário da classificação em `error_500`. Observe o resultado e o log antes de restaurar o provider. O mapeamento atual espera primário `openai_large` e fallback `anthropic_large`.

```bash
curl -sS -X POST "$FAKE_URL/admin/reset"
curl -sS -X POST "$FAKE_URL/admin/failures" \
  -H 'Content-Type: application/json' \
  -d '{"provider":"openai","model":"gpt-fake-large","mode":"error_500"}'
curl -sS -w '\nHTTP %{http_code} em %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  -X POST "$EDGE_URL/tickets/classification" \
  -d '{"ticket_id":"diagnostic-fallback","text":"Meu pedido nº 123456 chegou danificado. Vou abrir uma reclamação no Procon."}'
curl -sS "$FAKE_URL/admin/calls"
curl -sS -X POST "$FAKE_URL/admin/reset"
```

Para uma execução normal da política de fallback, o resultado esperado é sucesso por um destino alternativo equivalente; o log deve mostrar as tentativas no primário antes do destino de fallback, sem exceder duas tentativas por destino. A resposta/erro deve ser registrada exatamente como observada. Não invente um status HTTP específico para falha total sem conferir a resposta efetiva e o teste correspondente.

Para falha total, repita com ambos os providers/modelos `large` em `error_500` e restaure com `/admin/reset`, conferindo que a falha exposta é sanitizada e que não há fallback `mini` configurado atualmente. Faça isso por feature se estiver validando a tabela de fallback: a ordem primário/fallback muda conforme a matriz acima. Os modos `error_429`, `timeout`, `slow` e `midstream_error` existem no provider fake, mas a disponibilidade de um modo não é prova de uma política de retry/status para todos os caminhos. Em particular, `midstream_error` só valida a semântica de erro dentro de SSE quando o caminho de streaming é realmente exercitado; não infira esse resultado do runtime síncrono.

O reset final volta o provider a `normal` e limpa os logs. Se o comando de uma falha for interrompido, execute o reset no provider fake local antes de iniciar outro cenário.

## 4. Trocar modelo ou destino sem alterar a aplicação

**Código/configuração:** a aplicação pede `ticket.classify`, `ticket.suggest`, `ticket.extract` ou `report.topics`; o gateway resolve a capacidade para aliases e modelos físicos em `gateway/config.yaml`. Para mudar somente o provider/destino de uma feature, altere a lista da capacidade. Para usar outro modelo físico só em uma capacidade, crie um alias em `models` e mapeie a capacidade para esse alias — alterar `openai_large` diretamente pode afetar todas as capacidades que o reutilizam.

Exemplo de mudança restrita à capacidade de extração, para diagnóstico do mini:

```yaml
models:
  openai_extract_mini:
    provider: openai
    model: gpt-fake-mini
capabilities:
  ticket.extract: [openai_extract_mini, anthropic_large]
```

Após editar a configuração no ambiente local, reinicie somente o gateway, faça uma chamada de extração pela borda e verifique em `/admin/calls` o `provider` e o `model` recebidos:

```bash
docker compose restart gateway
curl -sS -w '\nHTTP %{http_code} em %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  -X POST "$EDGE_URL/tickets/extraction" \
  -d '{"ticket_id":"diagnostic-model-switch","text":"Nota fiscal 654321. Meu pedido nº 123456 veio com fone de ouvido bluetooth danificado."}'
curl -sS "$FAKE_URL/admin/calls"
```

A configuração é lida no início do processo do gateway; a mudança exige restart do gateway, mas não rebuild/restart do app. Compare o ID/estado do serviço `app` antes e depois se precisar demonstrar que ele não reiniciou. Prompts, schemas, regras de negócio e formato de resposta continuam sendo responsabilidade do código da aplicação e não são alterados por trocar o alias no gateway.

## 5. Degradação determinística do `mini` em extração

O provider fake demonstra um contraexemplo específico, não uma avaliação geral de qualidade semântica. `provider-fake/app/tasks.py` usa, para `large`, uma expressão regular que procura o número no contexto de `pedido` e procura um produto conhecido. Para qualquer tamanho diferente de `large`, usa o primeiro número de seis dígitos no texto e retorna `product: null`.

Reprodução direta e determinística da função do provider (não é chamada HTTP nem resultado medido pela borda):

```bash
cd provider-fake
python3.12 -c 'from app.tasks import extract; text="Tenho aqui a nota fiscal 654321. Meu pedido nº 123456 veio com fone de ouvido bluetooth danificado."; print("large:", extract(text, "large")); print("mini:", extract(text, "mini"))'
```

Resultado observado:

```text
large: {"order_number": "#123456", "product": "fone de ouvido bluetooth"}
mini: {"order_number": "#654321", "product": null}
```

A fixture de caracterização atual verifica o resultado do modelo grande; ela não mede a taxa de erro do mini. A configuração atual do gateway também não declara um destino `mini` nem fallback fraco. Portanto, este exemplo sustenta a degradação determinística desse caso específico, não uma conclusão estatística sobre modelos pequenos.

## 6. Verificações automatizadas e limites da evidência

Use Python 3.12, versão exigida pelo projeto:

```bash
pytest -q tests/characterization/test_http_contracts.py
pytest -q tests/unit/test_asgi_contracts.py tests/unit/test_gateway_policy.py
```

- `tests/characterization/test_http_contracts.py` envia requisições HTTP para a borda configurada por `HELPDESK_BASE_URL` (padrão `http://localhost:8000`) e caracteriza os contratos síncronos, incluindo validação de entrada.
- `tests/unit/test_gateway_policy.py` verifica política do gateway em processo isolado.
- `tests/unit/test_asgi_contracts.py` verifica o contrato do módulo ASGI, não a seleção do entrypoint pelo Compose.
- Para afirmar um resultado atual de F1–F4, execute os testes e os roteiros pela borda desta pilha, e confira os registros de `http://localhost:8090/admin/calls`. Testes isolados não substituem as medições de status/tempo pela borda.

### Registro desta revisão

Na verificação local de 2026-12-22, `GET http://localhost:8000/health` respondeu HTTP 200, mas a execução da suíte de caracterização contra essa porta terminou com 0 aprovados e 8 falhos. Os registros então presentes em `http://localhost:8090/admin/calls` mostravam tarefas `answer` e `embed`, não as quatro tarefas do provider fake deste helpdesk. Portanto, essas portas não foram aceitas como uma execução do Compose deste checkout e não são evidência de comportamento atual do projeto. Nenhuma configuração de falha foi alterada nesse serviço.

Na verificação inicial, os testes unitários com o Python 3.9 padrão falharam ao avaliar anotações `str | None`, incompatíveis com esse interpretador; o Python 3.12.7 ainda não tinha `pytest` instalado. Na repetição de 2026-12-22, usei um ambiente virtual temporário com Python 3.12.7, `pytest` 9.2.0 e as dependências declaradas em `app/requirements.txt` e `gateway/requirements.txt`: `tests/unit/test_asgi_contracts.py` e `tests/unit/test_gateway_policy.py` passaram, totalizando 25 testes em 0,67 s. A caracterização HTTP não foi executada contra aquelas portas locais, pois `docker compose ps` não mostrou serviços ativos para este checkout e as portas previamente observadas não foram identificadas com segurança como sua pilha. A reprodução direta do exemplo `mini` acima também produziu as saídas documentadas. Essa suíte foi executada antes do handoff da refatoração de `report` descrita na seção 7.

Em uma execução isolada posterior, no mesmo dia e ainda no snapshot anterior à refatoração de `report`, a caracterização foi executada contra uma pilha Compose deste checkout com project name exclusivo `helpdesk-diag-20261222155232-73831`. O override removeu os `env_file` herdados, usou variáveis fake locais e publicou a borda e o provider fake em portas aleatórias vinculadas a `127.0.0.1` (`32769` e `32768`, respectivamente); os mounts do checkout usados pela pilha eram somente leitura. Não foi lido `.env` nem conteúdo de arquivo ignorado. Com Python 3.12.7 e `pytest` 9.2.0, `tests/characterization/test_http_contracts.py` terminou com **8 passed in 28.49s**. A borda respondeu `{"status":"ok"}` em `/health`, e `/admin/calls` confirmou chamadas HTTP 200 para `classify` (OpenAI `gpt-fake-large`), `suggest` (Anthropic `claude-fake-large`), `extract` (OpenAI `gpt-fake-large`) e `topics` (Anthropic `claude-fake-large`). Nenhuma configuração de falha foi ativada.

**Status de evidência em 2026-12-22 (histórico, atualizado pela seção 8):** os números de latência mensal disponíveis à época eram os da v1; a caracterização HTTP passou (8 testes) em um Compose isolado antes do candidato, e os testes ASGI/política do gateway passaram (25 testes). A execução posterior de 2026-12-23 acrescentou baseline/candidato mensal, tempos por rota, falhas/retry/fallback e rejeição de cotas demo; ver a seção 8 para distinguir runtimes e limites.

## 7. Registro histórico de baseline e avaliação parcial (2026-12-22; status atualizado na seção 8)

A tag anotada local `v2-decoupled` resolve para o commit `e463d22f70efc50f23b0fedd57fab306eb3a3ebb`. A suíte unitária foi executada contra um arquivo temporário criado com `git archive v2-decoupled`, usando Python 3.12.7 e pytest 9.2.0: `39 passed in 1.08s`. Isso confirma a baseline unitária; não equivale a uma execução pela borda.

O vetor commit-backed de `report` é `(Ca=2, Ce=3, I=0.60, A=0.00, D=0.40)`. O script `scripts/architecture_metrics.py` usado no baseline tem blob Git `36ccc32764341aad070462ff52d3b7d55dc40aaa` e SHA-256 `447a841c3423f94733490390e180c0881c7f32bf4562c409b7440f966fbdacc0`. Os artefatos foram regenerados contra o commit v2; o `.revision` atualizado na working tree será persistido no commit local de evidências. O arquivo histórico guardado na tag ainda contém a tree SHA `57f3dce819fdb1370e854dd66b05e03314f4a52f`, não um commit.

A caracterização anterior de 8 testes aprovados usou um Compose isolado construído do checkout que se tornou a tag, antes da criação da tag. Não foi repetida a partir do arquivo da tag nesta retomada. O Docker client informou que não conseguia conectar ao daemon Colima; a chamada mensal `POST /reports/topics` não foi enviada. Nenhum endpoint do provider fake foi chamado e não houve cleanup, prune ou restart do Docker. Nenhum `.env` ou arquivo ignorado foi lido.

O handoff restrito para refatorar `app/helpdesk/report.py` e testes focados foi concluído e revisado independentemente. O módulo removeu a dependência de `.schemas`, definiu `_ReportPeriod` como `Protocol` e modelos Pydantic locais para o resultado, mantendo a chamada lógica `report.topics` e sem importar SDK/provider/modelo físico. A rota pública `main.py` e seu `response_model` não foram alterados. O teste focado compara o `model_dump(mode="json")` com os campos e valores esperados; não exercita a rota FastAPI. Como os modelos de resultado locais duplicam os DTOs públicos de `schemas.py`, a possibilidade de drift é uma ressalva de manutenção.

A avaliação estrutural foi executada com `python3 scripts/architecture_metrics.py app/helpdesk` sobre o **working tree não commitado**. Em `report`, o vetor passou do baseline imutável `(Ca=2, Ce=3, I=0.60, A=0.00, D=0.40)` para `(Ca=2, Ce=2, I=0.50, A=0.33, D=0.17)`: a meta pré-definida de reduzir `Ce` em pelo menos 1 sem elevar `Ca` foi atingida. A dependência removida também altera a métrica de `schemas` (`Ca=5` neste snapshot). O vetor completo calculado é:

```text
component,ca,ce,i,a,d
asgi,0,9,1.00,0.00,0.00
classification,2,2,0.50,0.00,0.50
config,3,0,0.00,0.50,0.50
extraction,2,2,0.50,0.00,0.50
gateway_adapter,2,2,0.50,0.00,0.50
llm,0,1,1.00,0.00,0.00
main,2,5,0.71,0.00,0.29
ports,8,0,0.00,0.50,0.50
report,2,2,0.50,0.33,0.17
schemas,5,0,0.00,0.00,1.00
suggestion,2,2,0.50,0.00,0.50
sync_runtime,0,4,1.00,0.00,0.00
tickets,1,0,0.00,0.00,1.00
```

O vetor não foi arquivado como CSV `.revision` de um commit candidato, portanto é uma observação provisória do working tree, não uma medição commit-backed. O teste focado do resultado e os 15 testes de `test_architecture_metrics.py` passaram, totalizando **16 passed** com pytest 8.4.2/Python 3.9. A execução do módulo ASGI completo com Python 3.9 terminou em **2 passed, 2 failed, 5 errors**: os caminhos que importam `schemas.py` falham em `order_number: str | None`, sintaxe incompatível com esse interpretador. O Python 3.12.7 disponível não tinha pytest instalado; dependências não foram instaladas nesta retomada, assim a suíte completa não foi validada no runtime requerido.

O Docker client não conseguiu conectar ao daemon Colima; a requisição mensal `POST /reports/topics` não foi enviada, nenhum endpoint do provider fake foi chamado e não houve cleanup, prune ou restart. Portanto, não há status HTTP, duração, `Content-Type`, primeiro byte, corpo da rota, `/admin/calls`, evidência de retry/fallback/cota nem comparação mensal pós-candidato. A meta estrutural atingida e os testes focados **não equivalem a aceite humano nem demonstram benefício operacional**. A decisão de aceitar/rejeitar/revisar continua pendente.

## 8. Coleta do piloto em Compose isolado (2026-12-23)

### Contexto e separação dos runtimes

Todas as chamadas operacionais desta seção usaram exclusivamente o provider fake local e credenciais descartáveis; nenhum provider real foi chamado. As pilhas foram isoladas por nomes de projeto e portas ligadas a loopback. Na reexecução de 2026-12-23, o fake foi restaurado com `POST /admin/reset` e somente os quatro containers do projeto isolado `helpdesk-pilot-edge-20261223` foram parados após a captura; os volumes não foram removidos. Naquela coleta, o `compose.yaml` usado pela pilha isolada não foi alterado; o Compose do checkout atual, em revisão posterior, seleciona `helpdesk.asgi:app` conforme a seção “Runtime efetivamente selecionado”.

| Execução | Código/runtime efetivo | Borda local | Evidência |
|---|---|---|---|
| Baseline `v2-decoupled` | Arquivo da tag, `helpdesk.sync_runtime:app` | `127.0.0.1:18081` | Caracterização síncrona e relatório mensal da baseline |
| Candidato `report` | Snapshot candidato, override explícito para `helpdesk.asgi:app` | `127.0.0.1:18080` | Contrato ASGI pela borda e cenários operacionais |

A janela e a carga do relatório mensal foram iguais (`2026-08-01` a `2026-08-31`, 5.000 tickets), mas os entrypoints são diferentes. Portanto, os resultados mostram comportamento dos dois runtimes testados, não causalidade isolada da mudança em `report`. Naquela coleta, o override ASGI foi específico à pilha isolada do candidato e não alterou o arquivo usado na baseline. O Compose do checkout atual seleciona ASGI, sem mudar a proveniência histórica desses resultados.

A caracterização HTTP `tests/characterization/test_http_contracts.py` foi executada contra a borda síncrona isolada da baseline: **8 passed em 28,52 s**. Essa evidência permanece distinta dos testes `TestClient` em processo do módulo ASGI.

### Métrica candidata commit-backed

A métrica candidata foi calculada sobre um commit local temporário cujo tree é exatamente `18f0e863d446d9a710e2b85f9fa53005d3242114` (tree do index no início desta coleta), parent `e463d22f70efc50f23b0fedd57fab306eb3a3ebb`. O SHA candidato é `aeab125901537a0320a0dabce56d67e8b48e5f58`; `metrics/results/report-pilot-candidate.revision` contém esse SHA. A referência temporária usada pelo gerador foi removida após a geração; não foi criada tag nem houve push, movimento de `HEAD` ou alteração do index.

Com o mesmo `scripts/architecture_metrics.py`, `report` passou de `(Ca=2, Ce=3, I=0.60, A=0.00, D=0.40)` na baseline para `(Ca=2, Ce=2, I=0.50, A=0.33, D=0.17)` no candidato. O CSV, SVG e HTML completos estão em `metrics/results/report-pilot-candidate.*`; o `.revision` registra a proveniência. Os artefatos `v2-decoupled.*` existentes foram preservados. Este é um resultado estrutural, não um SLO nem prova de prontidão operacional.

### Relatório mensal pela borda

| Medida | Baseline v2, `sync_runtime` | Candidato, override ASGI |
|---|---|---|
| POST da janela de 31 dias/5.000 tickets | HTTP **504** após **30,043 s**; não foi observado resultado completo | Primeira execução: HTTP **202** em **0,026 s**. Reexecução com ledger do gateway reiniciado: HTTP **202** em **0,009387 s**. |
| Resultado do job | Não disponível; o trabalho upstream ainda não havia concluído no instante do 504 | Primeira execução: HTTP **200** após **48,675 s**. Reexecução: HTTP **200** após **49,032 s**, com `total_tickets: 5000` e 15 tópicos. |
| Chamadas `topics` em `/admin/calls` | **35** na captura, incluindo a caracterização anterior de um dia; 33 com HTTP 200 e 2 sem status final no momento da captura. Total registrado: 228.246 tokens de entrada; maior duração concluída: 9.853 ms. Não atribuir todos os 35 registros exclusivamente ao POST mensal. | Em cada execução: **34**, todas com HTTP 200; 222.114 tokens de entrada. Maior duração: 9.855 ms na primeira e 9.852 ms na reexecução. |

O `Content-Type` e o primeiro byte do GET final não foram preservados no registro resumido desta coleta; não se fazem afirmações sobre esses campos. O 504 da baseline é o runtime síncrono esperado na comparação e não deve ser confundido com o 504 histórico da v1.

### F1, F2, falhas, fallback e cotas

- **F1 fallback:** com OpenAI em `error_429`, foram observadas duas tentativas OpenAI com 429 seguidas de sucesso Anthropic. A rota retornou HTTP **200 em 1,268 s** (`product_defect`, prioridade `high`). O cenário de fallback bem-sucedido ficou dentro do alvo F1 de 3 s.
- **F1 `slow`:** depois de reiniciar apenas o gateway candidato para zerar seu ledger em memória, a classificação retornou HTTP **200 em 11,284 s**. Esse cenário excede o alvo de 3 s.
- **F1 `timeout`:** a borda retornou HTTP **503 em 22,022 s** com `Gateway total deadline exceeded`, sem 504 do Nginx nesse cenário. O limite síncrono documentado de 15 s não foi atendido. No snapshot de `/admin/calls`, havia duas tentativas OpenAI `classify` com status upstream 504 e duração nula; o gateway aplicou seu deadline total.
- **F2 normal:** HTTP **200**, primeiro chunk de conteúdo em **0,824 s**, **613 chunks**, evento terminal `end`, tempo total **18,188 s**. O primeiro chunk atende o alvo de 1,5 s; o tempo total não é comparado a um limite que não foi especificado aqui.
- **F2 falha midstream:** HTTP **200** e 153 chunks parciais antes do evento `error`, em **5,159 s**; o detalhe interno do provider não foi exposto ao cliente.
- **F3 falha nos dois providers (execução inicial):** ambos configurados em `error_500`; o POST foi aceito em HTTP **202 / 0,007 s**, o job chegou a `failed` em aproximadamente **1,03 s**, e o endpoint de resultado respondeu HTTP **409** com motivo sanitizado. `/admin/calls` mostrou 18 tentativas OpenAI e 18 Anthropic, todas HTTP 500. A falha ficou visível dentro do limite de 60 s.
- **F3 falha nos dois providers (reexecução de 2026-12-23):** com ambos em `error_500`, job `4e21cdd9-54d7-41a6-b9b7-a440e66a31a2` foi aceito em HTTP **202 / 0,005687 s**, observado como `failed` em ~**1,024 s**, e o endpoint de resultado respondeu HTTP **409** em ~**1,032 s** com o mesmo motivo sanitizado. `/admin/calls` estabilizou em 44 chamadas `topics` não-streaming: 22 OpenAI e 22 Anthropic, todas HTTP 500 (293.340 tokens de entrada reportados pelo fake). O status do job mostrou `completed_batches: 0` e `total_batches: 0`; não usar esses contadores como evidência de progresso detalhado. Nos logs do gateway houve oito respostas HTTP 503 e cinco HTTP 429 durante requisições concorrentes. O resultado 409 e a falha do provider são observados, mas a causa específica dos 429 não foi capturada: o log de acesso não distingue orçamento de limite de taxa e nenhum corpo explicativo foi preservado. A falha continuou visível em ~1 s, dentro do limite de 60 s.
- **F3 falha parcial associada a 429 e reexecução normal (2026-12-23):** o job `b259fb76-2c77-4271-be54-68caad0e081d` falhou após **22/34** lotes. O fake registrou 30 chamadas Anthropic `topics`, todas HTTP 200; nos logs do gateway houve quatro respostas HTTP 429. O motivo desses 429 não foi preservado, portanto não atribuí-los conclusivamente a orçamento ou taxa. O reset do fake (`POST /admin/reset`) limpa modos e chamadas, mas não o ledger de orçamento em memória do gateway. Após reiniciar somente o gateway isolado, a reexecução normal `3f109a0e-c01e-4e59-bb06-7173064099e6` concluiu: HTTP **202 / 0,009387 s**, resultado HTTP **200 em 49,032 s**, 5.000 tickets, 15 tópicos e 34 chamadas Anthropic `topics` HTTP 200. Esse resultado é de `asgi:app`, não da comparação síncrona baseline.
- **Cota de orçamento demo:** chamada app→gateway privado foi recusada em HTTP **429** (`Gateway key budget exceeded`) sem chamada ao provider.
- **Cota de taxa demo:** com limite de 1 req/min, a primeira chamada foi HTTP **200** (`openai_large`) e a segunda HTTP **429** (`Gateway key request limit exceeded`); somente a primeira chegou ao provider. Essas duas verificações usaram chaves demo e não demonstram consumo/limite da chave de runtime configurada para US$ 5/600 req/min.

### Testes automatizados e interpretação

Em Python 3.12.7, ambiente temporário `uv` e versões pinadas, foi executado:

```bash
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.12 \
  --with 'pytest==8.3.4' --with 'fastapi==0.115.6' \
  --with 'uvicorn==0.34.0' --with 'httpx==0.28.1' \
  --with 'PyYAML==6.0.2' python -m pytest -q -p no:cacheprovider \
  tests/unit/test_asgi_contracts.py tests/unit/test_gateway_policy.py \
  tests/unit/test_architecture_metrics.py
```

Resultado da coleta inicial: **41 passed em 0,93 s**, com um aviso de depreciação Starlette/AnyIO. Reexecução em 2026-12-23, com o mesmo comando e versões pinadas: **45 passed em 0,49 s**, com o mesmo aviso. A suíte cobre contrato ASGI em `TestClient`, política do gateway e métricas; não substitui as medições HTTP Compose acima. Nenhum arquivo de dependências do projeto foi alterado.

**Limites e conclusão da coleta:** na seção 8, a baseline síncrona usou `sync_runtime` e o candidato usou override ASGI na pilha isolada; o Compose do checkout atual seleciona ASGI. O fallback, streaming, falha assíncrona e quotas foram observados apenas nos cenários descritos. Naquela implementação, o manager de jobs e o ledger de cotas eram em memória; a validação F3 posterior com Redis compartilhado está delimitada à seção 11 e não apaga essa proveniência. A seção 11 demonstra continuidade somente nos restarts graciosos observados, não tolerância a falha abrupta, zero-loss ou prontidão de produção. O candidato da seção 8 completou o relatório mensal, mas a mudança de runtime limita a comparação; F1 não cumpriu os alvos de 3 s/15 s naquela coleta. Evidência técnica coletada não equivale a aceite: a decisão de aceitar, rejeitar ou pedir revisão continua pendente.

## 9. Reexecução do harness local isolado (2026-12-23)

O harness `scripts/pilot_validation.py` foi executado com `--suite all`, snapshots imutáveis e overlays allowlisted do working tree, projetos Compose exclusivos, portas loopback e provider fake. O comando terminou com código 1 porque a condição explícita da comparação mensal — todas as requisições retornarem HTTP 200 — falhou; `error` foi `null`, e F1, admissão e estado não tiveram critérios falhos. O relatório JSON foi gravado em arquivo temporário `helpdesk-pilot-20261223T135052Z-be09480a.json`; `HEAD` permaneceu em `e463d22f70efc50f23b0fedd57fab306eb3a3ebb` durante a execução.

### Comparação pareada em runtime síncrono

Foram executadas duas repetições por braço, com `helpdesk.sync_runtime:app`, mesma infraestrutura/configuração do gateway e edge, mesmo fake e mesmo dataset de 5.000 tickets. O hash da infraestrutura e o hash do dataset foram idênticos; a diferença entre as referências dentro de `app/helpdesk/` é somente `app/helpdesk/report.py`. A baseline foi `e463d22f70efc50f23b0fedd57fab306eb3a3ebb`, e o snapshot candidato `aeab125901537a0320a0dabce56d67e8b48e5f58`.

| Braço/repetição | POST mensal pela borda | Chamadas `topics` ao fake |
|---|---|---|
| Baseline, 1 | HTTP 504 em 29,722 s | 34 HTTP 200; mediana 9.826 s |
| Candidato, 1 | HTTP 504 em 29,612 s | 34 HTTP 200; mediana 9.827 s |
| Baseline, 2 | HTTP 504 em 29,583 s | 34 HTTP 200; mediana 9.827 s |
| Candidato, 2 | HTTP 504 em 29,588 s | 34 HTTP 200; mediana 9.826 s |

A condição `all_report_requests_returned_200` ficou falsa. Para esta carga, a alteração de `report.py` não removeu o limite síncrono de aproximadamente 30 s da borda; os trabalhos upstream continuaram a completar as 34 chamadas fake, sem que isso convertesse os 504 em sucesso para o cliente. Este par controla o runtime e a infraestrutura para comparar essas duas referências pós-decoupling, mas não estima o efeito da decoupling original nem prova causalidade para produção.

### F1, admissão e estado de processo

- A imagem do gateway carregou a política de classificação `upstream_timeout_seconds: 2` e `max_total_seconds: 12`. No modo normal, F1 retornou HTTP 200 em **1,120 s**. Com OpenAI fake em 429, houve duas respostas OpenAI 429 seguidas de sucesso Anthropic; a rota respondeu HTTP 200 em **1,261 s**. Dois casos `timeout` retornaram HTTP 503 em **8,140 s** e **8,159 s**, antes de 15 s e sem 504 da borda; a recuperação normal retornou HTTP 200 em **1,098 s**. O modo `slow` retornou HTTP 503 em **8,136 s** e permanece classificado somente como stress. Todos os critérios F1 deste harness passaram. Estas medições pertencem à política e snapshot verificados nesta execução; não substituem nem reescrevem os valores da coleta anterior na seção 8.
- Nova execução F1 em [f1-sync-compose-20261223-r3.json](../../metrics/results/f1-sync-compose-20261223-r3.json): runtime `helpdesk.sync_runtime:app`; base commit `aeab125901537a0320a0dabce56d67e8b48e5f58`, base tree `18f0e863d446d9a710e2b85f9fa53005d3242114`, hash do candidato antes das transformações do harness `ccfea8609b5ebc2dd8c33a69a46a2d6acf13bd9168206ef6a455deaf8389d2d3`; dataset de 5.000 tickets (SHA-256 `3a417fbae03ab412f34d797be1f1f801d3aff1905d7711193ad4e5df397e30d4`). O modo normal respondeu HTTP 200 em **1,150 s** (≤3 s); fallback após 429 respondeu HTTP 200 em **1,272 s**; os dois casos de timeout retornaram HTTP 503 em **8,262 s** e **8,290 s** (ambos <15 s e sem 504 da borda); a recuperação retornou HTTP 200 em **1,144 s**. Os quatro critérios F1 passaram. Para inicializar o runtime síncrono, somente na cópia isolada da suíte, o healthcheck da app foi temporariamente apontado de `/ready` para `/health`: o harness seleciona `helpdesk.sync_runtime:app`, que expõe `/health`, enquanto `/ready` é registrado por `helpdesk.asgi:app`. A cópia efetiva da suíte registrou SHA-256 `6d8b154b7b24e88fb3039f528cf0885afaa978650df6387009a783a041c71bcc`; o override não foi aplicado ao working tree. As tentativas r1/r2 falharam antes de medir (daemon indisponível e, depois, healthcheck incompatível); não são resultados de latência.
- Na retomada, [r4](../../metrics/results/f1-sync-compose-20261223-r4.json) falhou durante `docker compose up`, antes de qualquer medição; o relatório preserva a tentativa, mas não estabelece uma causa além do erro no startup. A inspeção do runner mostrou que o caminho F1 não aplicava o override documentado do healthcheck. O harness agora altera `/ready` para `/health` **somente** na cópia Compose isolada de F1 e registra esse override na proveniência; o `compose.yaml` do working tree não é alterado por isso.
- A reexecução em [f1-sync-compose-20261223-r5.json](../../metrics/results/f1-sync-compose-20261223-r5.json) passou os quatro critérios, com o mesmo hash do candidato `ccfea8609b5ebc2dd8c33a69a46a2d6acf13bd9168206ef6a455deaf8389d2d3`, o mesmo dataset de 5.000 tickets e `HEAD` inalterado. O modo normal respondeu HTTP 200 em **1,137 s** (≤3 s); fallback após duas respostas OpenAI fake 429 respondeu HTTP 200 em **1,213 s**; os dois casos `timeout` retornaram HTTP 503 em **8,132 s** e **8,108 s** (<15 s, sem 504 da borda); a recuperação respondeu HTTP 200 em **1,124 s**. `slow` retornou HTTP 503 em **8,144 s** e segue apenas como stress, não critério de aceite. A cópia efetiva da suíte registrou SHA-256 `5e531ebd017b6ef6acc9b048a52fb673c9cdd0252d458909a1bf0e9a4e191da3`; nenhuma dessas medições acessou provider real ou staging.
- Na rejeição por orçamento, o gateway e o app registraram `admission_budget_limit` com o mesmo correlation ID; a mensagem pública do job permaneceu sanitizada e houve **zero** chamadas ao provider. Na rejeição de limite de requests, ambos registraram `admission_request_limit` com correlation ID correspondente; o job também expôs somente a razão pública sanitizada e o fake registrou **uma** chamada bem-sucedida anterior às rejeições. Os critérios de admissão passaram. Respostas concorrentes adicionais foram agregadas no log do gateway; a evidência do app foi correlacionada à chamada que falhou no job. Não foram preservados prompts, chaves ou corpos brutos no relatório.
- A verificação de estado confirmou: primeira chamada à instância 1 HTTP 200, segunda chamada à mesma instância HTTP 429, primeira chamada à instância 2 HTTP 200, e chamada à instância 1 HTTP 200 após restart do gateway. Um job estava `running` antes do restart da app e sua consulta passou a HTTP 404 após o restart. Todos os critérios locais de ledger/job passaram; isso demonstra perda de estado local, **não** readiness multi-réplica.
- A primeira tentativa da suíte de estado havia consultado a raiz do gateway (`/`) após o restart, embora o health endpoint real seja `/health`; o 404 observado era do caminho incorreto, não uma falha de saúde do gateway. O harness agora consulta `gateway1 + "/health"`; a suíte isolada passou todos os critérios (relatório temporário `helpdesk-pilot-20261223T134957Z-10c82584.json`, runtime `helpdesk.asgi:app`), assim como a suíte `all` após a correção.

### Testes automatizados e alcance

Com Python 3.12 e as dependências temporárias pinadas já listadas na seção 8, a execução de `tests/unit/test_asgi_contracts.py`, `tests/unit/test_gateway_policy.py` e `tests/unit/test_architecture_metrics.py` terminou em **52 passed, 1 warning, 0,58 s**. O aviso é a depreciação Starlette/AnyIO para `anyio.abc.BlockingPortal`. A alteração do harness também ficou sob esse conjunto de validações operacionais, mas não foi incluída nos testes unitários.

**Conclusão desta coleta:** os testes unitários focados, F1, admissão e observações de estado/restart da implementação então testada passaram nos critérios descritos; a execução combinada continua corretamente não-zero pelo HTTP 504 mensal em todos os braços síncronos. A comparação anterior com override ASGI permanece um experimento distinto e não causal. A seção 9 observou ledger e jobs process-local e perda do job após restart nessa implementação; a seção 11 registra a validação posterior com Redis compartilhado e continuidade nos restarts graciosos testados. Não houve provider real ou avaliação semântica contra ground truth. Falhas abruptas, zero-loss e prontidão de produção não foram comprovadas; aceite humano continua pendente.

## 10. Comparação nativa síncrona v1→v2 (2026-12-23)

Esta coleta fecha a comparação local entre as referências nativas, sem substituir nem misturar os experimentos das seções 8 e 9:

1. **Transição nativa v1→v2 (esta seção):** `v1-coupled` (`40d29e04b1cb4dcb6d7022f18b4db1b12c349349`, `helpdesk.main:app`, chamada direta ao fake) versus `v2-decoupled` (`e463d22f70efc50f23b0fedd57fab306eb3a3ebb`, `helpdesk.sync_runtime:app`, caminho pelo gateway). Estima o efeito do conjunto da transição síncrona na carga local; não isola causalidade do gateway.
2. **Comparação pós-decoupling da seção 9:** baseline `e463d22` e candidata `aeab125`, ambas em `sync_runtime`, para observar o diff de `report.py` com infraestrutura/runtime comuns.
3. **Caminho ASGI/job documentado nas seções anteriores:** `helpdesk.asgi:app`, `202 Accepted` e polling de resultado; a implementação posterior com Redis compartilhado está descrita na seção 11. Esse caminho é separado para fins das comparações síncronas das seções 9–10 e não reclassifica os resultados nem sua proveniência.

O preflight verificou os commits e entrypoints acima, a mesma fonte da rota síncrona (SHA-256 `bb8535d83c721761e11e5c9e3e06b621ee2ee46de1e31b777f77b36a8146df62`), o mesmo dataset (`data/tickets.jsonl`, 5.000 tickets, `2026-08-01` a `2026-08-31`, SHA-256 `3a417fbae03ab412f34d797be1f1f801d3aff1905d7711193ad4e5df397e30d4`) e os mesmos insumos de edge/fake/dados (SHA-256 `579f4281e3901e96a153f102848f799f4ec788a913531b2fdd4be32876ff89bc`). O edge manteve o timeout de leitura de 30 s. Foram feitas duas repetições pareadas com ordem alternada. Os builds foram configurados sem acesso à rede, os destinos de inferência foram verificados como serviços fake locais e somente portas loopback foram publicadas; nenhum provider real ou staging foi contatado.

| Repetição/ordem | Referência e runtime | POST mensal pela borda | Chamadas fake no instante da resposta (HTTP 200 / pendentes; total) | Snapshot 11 s após a resposta (HTTP 200 / pendentes; total) |
|---|---|---:|---:|---:|
| 1 (1º) | v1-coupled — `helpdesk.main:app` | HTTP 504 / 29,646 s | 3 / 1; 4 | 4 / 1; 5 |
| 1 (2º) | v2-decoupled — `helpdesk.sync_runtime:app` | HTTP 504 / 29,627 s | 24 / 8; 32 | 32 / 2; 34 |
| 2 (1º) | v2-decoupled — `helpdesk.sync_runtime:app` | HTTP 504 / 29,649 s | 24 / 8; 32 | 32 / 2; 34 |
| 2 (2º) | v1-coupled — `helpdesk.main:app` | HTTP 504 / 29,632 s | 3 / 1; 4 | 4 / 1; 5 |

As chamadas observadas foram `anthropic` / `claude-fake-large` / `topics`. Os snapshots após 11 s foram coletados mantendo a app ativa; eles ainda mostram chamadas pendentes (uma em cada execução v1 e duas em cada execução v2). Não são contagens finais de processamento nem prova de conclusão de todos os trabalhos. Em todas as quatro execuções, o critério `all_report_requests_returned_200` **falhou**: HTTP 504 continua sendo falha para o cliente, mesmo que algumas chamadas ao fake retornem HTTP 200 depois. O relatório estruturado é [`metrics/results/report-pilot-transition-20261223-r1.json`](../../metrics/results/report-pilot-transition-20261223-r1.json); registra `error: null`, `HEAD` inalterado (`e463d22`) e sumarização de critérios 3 pass, 1 fail, 0 not applicable. A primeira tentativa anterior à coleta bem-sucedida foi interrompida no health check local por incompatibilidade de acesso host/porta da rede Docker interna; ela não produziu medições e não compõe a tabela.

### Checklist do piloto após a comparação nativa

- **Evidência local concluída:** refs/entrypoints nativos, paridade dos insumos compartilhados, duas repetições alternadas, snapshots do fake, relatório reproduzível e testes focados abaixo.
- **Falha observada:** as quatro respostas mensais síncronas foram HTTP 504 em aproximadamente 29,6 s; o critério de sucesso HTTP 200 permanece falho.
- **Limite da comparação síncrona / não comprovado para produção:** a seção 10 não avalia durabilidade de jobs, coordenação de workers, qualidade semântica contra ground truth aprovado ou comportamento com provider real. A validação F3 r5 posterior registra continuidade em restarts graciosos e quota entre gateways nos cenários descritos na seção 11; isso não prova tolerância a falha abrupta nem durabilidade/coordenação de produção. N/A não é contado como passe.
- **Dependências externas:** nenhuma execução de staging/provider real foi feita; eventual validação externa exige endpoint, método de acesso e autorização apropriados, ainda não fornecidos.
- **Decisão humana pendente:** aceitar, rejeitar ou pedir revisão do piloto, e qualquer decisão de prontidão de produção, continuam fora da conclusão do agente.

Com Python 3.12 e as dependências temporárias pinadas descritas na seção 8, os testes `test_asgi_contracts.py`, `test_gateway_policy.py`, `test_architecture_metrics.py` e `test_pilot_validation.py` terminaram em **55 passed, 1 warning, 0,55 s**. O aviso continua sendo a depreciação Starlette/AnyIO para `anyio.abc.BlockingPortal`. Os testes não alteram o resultado HTTP da comparação nem comprovam comportamento em produção. Após a alteração do runner F1, a tentativa de executar `test_pilot_validation.py` com Python 3.12 não iniciou porque `pytest` não está instalado nesse interpretador (`No module named pytest`); a verificação direta do override em cópia temporária passou e confirmou que o `compose.yaml` original permaneceu inalterado. O teste unitário novo foi adicionado, mas não está coberto pela contagem histórica de 55.

## 11. F3 assíncrono em Redis compartilhado (2026-12-23)

O desenho da fila, do worker e dos limites de entrega/durabilidade está registrado na [proposta ADR 0003](../adr/0003-relatorios-assincronos-redis-worker.md).

A execução mais recente do harness em `--suite state` está registrada em [`metrics/results/f3-state-compose-20261223-r5.json`](../../metrics/results/f3-state-compose-20261223-r5.json). Ela exercitou o runtime **`helpdesk.asgi:app`** sobre uma pilha Compose isolada com provider fake e chaves sintéticas. A fonte candidata usou base commit `aeab125901537a0320a0dabce56d67e8b48e5f58` (tree `18f0e863d446d9a710e2b85f9fa53005d3242114`) mais os overlays allowlisted listados no JSON; seu SHA-256 é `ccfea8609b5ebc2dd8c33a69a46a2d6acf13bd9168206ef6a455deaf8389d2d3`. O `HEAD` permaneceu `e463d22f70efc50f23b0fedd57fab306eb3a3ebb` do início ao fim (`git_head_unchanged: true`).

**Escopo e separação:** esta validação F3 assíncrona não reexecutou a comparação síncrona nativa v1→v2 da seção 10. A evidência histórica permanece no relatório [`report-pilot-transition-20261223-r1.json`](../../metrics/results/report-pilot-transition-20261223-r1.json), separada dos resultados F3; as quatro respostas HTTP **504** continuam classificadas como falhas do critério de sucesso HTTP 200. Resultados de F3 não alteram nem reclassificam aquela comparação.

| Verificação | Observação em `r5` | Critério |
|---|---|---|
| Relatório completo | 5.000 tickets, 15 tópicos, 34 lotes de 150, até 8 lotes paralelos | Passou |
| Aceite e polling | POST HTTP **202**, `Location` e `Retry-After: 1`; polling pendente HTTP **200**; conclusão HTTP **303** e GET separado HTTP **200** | Passou |
| Quota entre Gateways | Primeira chamada no gateway 1 HTTP **200**; gateway 2 HTTP **429**; após restart do gateway 1, mesma chave HTTP **429** | Passou |
| Restart da aplicação | Com Redis e worker ativos, o relatório completo continuou acessível: status HTTP **303**, resultado HTTP **200**, 5.000 tickets e 15 tópicos | Passou |
| Restart do worker com job pendente | Worker parado; job de 137 tickets enfileirado e observado pendente (HTTP **200**); após iniciar o worker, status HTTP **303** e resultado HTTP **200**, com 15 tópicos | Passou |
| Restart gracioso do Redis com job pendente | Worker parado; segundo job de 137 tickets observado pendente; Redis parado/iniciado mantendo a mesma identidade de volume `/data`; depois da recuperação do worker, status HTTP **303** e resultado HTTP **200**, com 15 tópicos | Passou |
| Controle concluído no restart do Redis | O relatório completo original permaneceu com status HTTP **303**, resultado HTTP **200** e corpo idêntico ao snapshot pré-restart | Passou |
| Persistência/configuração Redis | Mesmo volume antes/depois; `appendonly=yes`, `appendfsync=everysec`; Redis, worker, app, gateways e edge saudáveis após recuperação | Passou |

O artefato `r5` registra **17 critérios pass, 0 fail e 0 not applicable**; o dataset tem SHA-256 `3a417fbae03ab412f34d797be1f1f801d3aff1905d7711193ad4e5df397e30d4`. Os jobs de restart usam deliberadamente apenas o primeiro dia do período solicitado (137 tickets no fixture), enquanto o relatório completo de 5.000 tickets é validado separadamente. Isso mantém o teste de recuperação exercitando inferência real sem repetir três vezes a carga mensal completa.

As tentativas `r1`–`r4` foram mantidas sem sobrescrita. `r1` não iniciou por indisponibilidade do daemon Docker. `r2` cobriu o restart da aplicação com Redis e worker ativos, mas não os dois cenários pendentes desta validação. `r4` terminou com 14 critérios pass e 3 fail; os jobs/resultados reportados retornaram HTTP **409**. O artefato de `r4` não preservou diagnóstico suficiente para atribuir a causa, então não o reinterpretar como sucesso. `r3` permanece preservado como registro histórico; `r5` é a evidência atual para os dois cenários pendentes, enfileirados com o worker parado.

Com Python 3.12.7, o teste focado atualizado `tests/unit/test_pilot_validation.py` terminou em **12 passed**; o harness `r5` terminou sem erro e com todos os critérios aprovados.

Esta evidência é limitada ao provider fake, ao dataset sintético e aos restarts observados. O Redis foi reiniciado graciosamente, mantendo o volume e AOF com `appendfsync everysec`; isso **não** demonstra tolerância a falha abrupta do Redis/host, zero-loss ou durabilidade de produção. Também não há avaliação semântica contra ground truth, staging ou provider real. O resultado continua restrito ao runtime e ao Compose registrados no artefato.
