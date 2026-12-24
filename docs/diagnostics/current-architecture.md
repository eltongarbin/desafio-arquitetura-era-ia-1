# Diagnóstico reproduzível da arquitetura atual

Este roteiro separa fontes de evidência que não devem ser misturadas: medições da v1 acoplada, comportamento demonstrado pelo código, testes unitários e observações feitas pela borda do Compose. Os números da v1 permanecem em [v1-coupled.md](v1-coupled.md); este documento não os recalcula nem os apresenta como resultados da versão atual.

## Como interpretar as evidências

- **Histórico v1** — observação medida contra o starter não modificado, através de `http://localhost:8000`, registrada em `docs/diagnostics/v1-coupled.md`.
- **Código/configuração** — comportamento deduzido da implementação/configuração versionada; não equivale a uma medição pela borda.
- **Teste unitário** — contrato exercitado em processo isolado. Não prova que o caminho esteja selecionado pelo Compose.
- **Compose/borda** — só preencher com uma execução real pela borda `localhost:8000`, registrando status, duração e `/admin/calls`.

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

**Código/configuração:** `compose.yaml` inicia `helpdesk.sync_runtime:app`. Esse é o caminho que deve ser observado ao chamar a borda padrão. `app/helpdesk/asgi.py` contém caminhos separados para sugestão em SSE e relatório assíncrono, cobertos por `tests/unit/test_asgi_contracts.py`; os testes não demonstram que esses caminhos sejam servidos pelo Compose atual.

Assim, não se deve afirmar que F2 está em streaming ou que F3 responde `202 Accepted` apenas porque esses handlers existem ou porque seus testes unitários passam. Confirme o `Content-Type` e o status HTTP pela borda. O contrato de caracterização em `tests/characterization/test_http_contracts.py` fixa respostas JSON síncronas para as quatro rotas, inclusive uma solicitação de relatório de um dia.

| Feature | Rota pública | Capacidade lógica | Destinos configurados (primário → fallback técnico) |
|---|---|---|---|
| F1 — classificar | `POST /tickets/classification` | `ticket.classify` | `openai_large` → `anthropic_large` |
| F2 — sugerir resposta | `POST /tickets/reply-suggestion` | `ticket.suggest` | `anthropic_large` → `openai_large` |
| F3 — relatório de temas | `POST /reports/topics` | `report.topics` | `anthropic_large` → `openai_large` |
| F4 — extrair pedido | `POST /tickets/extraction` | `ticket.extract` | `openai_large` → `anthropic_large` |

Os mapeamentos e a política estão em `gateway/config.yaml`. A configuração declara duas tentativas por destino, backoff de 0,1 s, timeout de upstream de 18 s e limite total de 22 s. Isso limita o trabalho do gateway abaixo do timeout de 30 s da borda, mas **não comprova** o requisito de resposta síncrona em até 15 s. A política também não demonstra, por si só, as metas de primeiro trecho da F2 ou de aceite assíncrono da F3.

A configuração também declara cotas: US$ 5 e 600 requisições/minuto para a chave de runtime da aplicação; as chaves de demonstração separadas declaram US$ 0,000001/600 req/min e US$ 5/1 req/min. O próprio arquivo informa que as chaves de demonstração não são montadas na aplicação. Isso comprova os limites configurados, não uma rejeição observada: não há aqui medição de status HTTP, contador de chamadas ou consumo ao atingir essas cotas.

## 1. Relatório mensal e o 504 histórico

### Evidência histórica

Na v1, o relatório de um dia (2026-08-01) retornou HTTP 200 em 9,719 s, com 137 tickets e 15 grupos. O relatório mensal (2026-08-01 a 2026-08-31) recebeu HTTP 504 da borda após 29,638 s; o provider registrou quatro chamadas de `topics`, três concluídas com HTTP 200 e uma sem status final. A medição e a explicação estão em `docs/diagnostics/v1-coupled.md`.

A causa observada foi o trabalho síncrono sem bytes de resposta antes do timeout fixo de 30 s em `edge/nginx.conf`. O 504 da borda não cancela automaticamente o processamento que já está ocorrendo na aplicação; na medição histórica, a aplicação foi reiniciada para interromper o relatório em andamento. Não reproduza esse reinício como evidência de cancelamento.

### Código atual e reprodução

`app/helpdesk/report.py` processa os tickets em lotes de 150, com até oito lotes em paralelo. O `sync_runtime` continua sendo o entrypoint do Compose. `app/helpdesk/asgi.py` tem um fluxo de job assíncrono separado; seu código/teste não transforma o caminho síncrono do Compose em `202 Accepted`.

Rode o cenário abaixo apenas com a pilha local normal. A chamada pode durar; o comando limita a espera do cliente a 45 s e registra status/tempo. Depois, compare o corpo e os registros do provider:

```bash
curl -sS --max-time 45 -o /tmp/helpdesk-monthly-report.json \
  -w 'HTTP %{http_code} em %{time_total}s\n' \
  -H 'Content-Type: application/json' \
  -X POST "$EDGE_URL/reports/topics" \
  -d '{"start":"2026-08-01","end":"2026-08-31"}'
curl -sS "$FAKE_URL/admin/calls"
```

**Não há medição atual pela borda registrada neste documento.** A medição mensal de 504 acima é exclusivamente histórica; a implementação atual de lotes é código/configuração até que o comando seja executado contra o Compose deste checkout. Se a rota responder JSON síncrono, registre isso como tal; não a descreva como assíncrona.

## 2. Sugestão de resposta e espera síncrona

### Evidência histórica

Na v1, a sugestão retornou HTTP 200 após 15,849 s, sem streaming, usando `claude-fake-large`. A espera longa e a ausência de bytes intermediários foram observadas pela borda. Esse valor não é uma medição do runtime atual.

### Código atual e reprodução

O caminho padrão selecionado pelo Compose é síncrono. O caminho SSE de `app/helpdesk/asgi.py` e os contratos de SSE em `tests/unit/test_asgi_contracts.py` são evidência separada; confirme que o Compose seleciona esse módulo antes de anunciar streaming.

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

Na verificação inicial, os testes unitários com o Python 3.9 padrão falharam ao avaliar anotações `str | None`, incompatíveis com esse interpretador; o Python 3.12.7 ainda não tinha `pytest` instalado. Na repetição de 2026-12-22, usei um ambiente virtual temporário com Python 3.12.7, `pytest` 9.2.0 e as dependências declaradas em `app/requirements.txt` e `gateway/requirements.txt`: `tests/unit/test_asgi_contracts.py` e `tests/unit/test_gateway_policy.py` passaram, totalizando 25 testes em 0,67 s. A caracterização HTTP não foi executada contra aquelas portas locais, pois `docker compose ps` não mostrou serviços ativos para este checkout e as portas previamente observadas não foram identificadas com segurança como sua pilha. A reprodução direta do exemplo `mini` acima também produziu as saídas documentadas.

Em uma execução isolada posterior, no mesmo dia, a caracterização foi executada contra uma pilha Compose deste checkout com project name exclusivo `helpdesk-diag-20261222155232-73831`. O override removeu os `env_file` herdados, usou variáveis fake locais e publicou a borda e o provider fake em portas aleatórias vinculadas a `127.0.0.1` (`32769` e `32768`, respectivamente); os mounts do checkout usados pela pilha eram somente leitura. Não foi lido `.env` nem conteúdo de arquivo ignorado. Com Python 3.12.7 e `pytest` 9.2.0, `tests/characterization/test_http_contracts.py` terminou com **8 passed in 28.49s**. A borda respondeu `{"status":"ok"}` em `/health`, e `/admin/calls` confirmou chamadas HTTP 200 para `classify` (OpenAI `gpt-fake-large`), `suggest` (Anthropic `claude-fake-large`), `extract` (OpenAI `gpt-fake-large`) e `topics` (Anthropic `claude-fake-large`). Nenhuma configuração de falha foi ativada.

**Status de evidência:** os números de latência do relatório mensal permanecem históricos da v1; a política, os mapeamentos e os caminhos de execução também são sustentados por código/configuração. Os testes unitários de ASGI e política do gateway passaram (25 testes), o exemplo `mini` é uma reprodução determinística local e a caracterização HTTP passou (8 testes) contra o Compose isolado deste checkout, confirmando os contratos de sucesso/validação e as quatro tarefas no gateway. Ainda não há medição atual do relatório mensal (a caracterização cobre apenas um dia), de tempo/primeiro byte por rota, de falhas/retry/fallback, nem de rejeição por cotas.
