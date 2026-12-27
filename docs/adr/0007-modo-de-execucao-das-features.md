# 0007. Escolha o modo de execução pelo contrato de cada feature

- Status: aceita
- Data: 2026-12-27
- Nível: software

## Contexto

As features têm contratos de resposta e duração distintos: classificação e extração retornam dados pequenos para a chamada corrente; sugestão se beneficia de texto incremental; o relatório do mês processa 5.000 tickets e precisa liberar a conexão de submissão antes do cálculo terminar. Forçar todas ao mesmo modo acoplaria o cliente ao tempo de geração ou deixaria de entregar progresso/resultados por contrato.

## Opções consideradas

1. Executar as quatro features sincronicamente e manter cada requisição aberta até o resultado integral: não atende ao caráter incremental de F2 nem ao trabalho longo de F3.
2. Colocar todas as features em jobs assíncronos: acrescenta polling e estado de job onde um resultado pequeno e imediato basta.
3. Escolher sincronismo, SSE ou Request-Reply assíncrono por contrato, preservando uma capacidade lógica própria para cada feature.

## Decisão

Usar o modo de resposta que atende ao consumidor sem alterar a capacidade lógica nem contornar o gateway:

### F1 — classificação: síncrona, JSON

O cliente precisa de categoria e prioridade para o ticket corrente. `POST /tickets/classification` recebe `ticket_id` e `text`, chama `ticket.classify` e responde com JSON (`ticket_id`, `category`, `priority`). Falhas de inferência são respostas HTTP explícitas e sanitizadas, não uma resposta de sucesso fabricada. A meta funcional é até 3 s; a política não-streaming de gateway limita uma tentativa upstream a 2 s e o deadline total da capability a 12 s, ambos abaixo do teto geral síncrono de 15 s.

### F2 — sugestão de resposta: streaming SSE

O consumidor pode exibir a sugestão enquanto ela é produzida, portanto `POST /tickets/reply-suggestion` negocia SSE com `Accept: text/event-stream`; cada trecho é `data: {"chunk": ...}` e a conclusão é `event: end`. Se a geração falhar depois de começar, a aplicação envia `event: error` in-band, pois o status HTTP já foi enviado. No gateway, o primeiro texto yielded encerra o failover; antes dele, retry e destino equivalente ainda podem ser tentados. O adapter usa timeout HTTPX de 13 s por inatividade de leitura e o gateway mantém deadline total de streaming compartilhado de 22 s; esses são limites distintos, não uma garantia de duração total de 15 s para o stream.

### F3 — relatório de tópicos: Asynchronous Request-Reply

O relatório mensal cobre 5.000 tickets e pode exceder o tempo de uma conexão curta. `POST /reports/topics` aceita o período e retorna HTTP 202 com `Location` e `Retry-After`; `GET` da URL de status retorna HTTP 200 enquanto `pending`, `running` ou `failed`, e HTTP 303 para o recurso quando `completed`. O resultado é HTTP 200; resultado ainda indisponível ou job falho responde HTTP 409, e a falha também fica visível no status com motivo. Redis/worker e os limites de admissão/execução são detalhados em `0003-relatorios-assincronos-redis-worker.md`.

### F4 — extração: síncrona, JSON

O consumidor precisa de `order_number` e `product` para o ticket submetido, sem polling de job. `POST /tickets/extraction` chama `ticket.extract` e retorna JSON validado; falha de inferência ou conteúdo inválido vira erro HTTP explícito e sanitizado. Para não deixar a extração herdar o deadline compartilhado de 22 s, `ticket.extract` limita a operação upstream a 13 s e o deadline total do gateway a 15 s. O adapter da aplicação tem timeout de transporte maior (26 s) para consumir a resposta do gateway; a resposta de timeout da capability deve vir primeiro. `mini` não é usado como fallback, conforme a decisão e a evidência por feature em `0002-gateway-resiliencia-fallback-sse.md`.

## Consequências

- F1 e F4 retornam resultado estruturado na mesma chamada e têm limite total de gateway explícito; erros permanecem observáveis sem vazar detalhe upstream.
- F2 oferece entrega incremental, mas o consumidor precisa tratar `error` in-band e não interpretar HTTP 200 como prova de geração completa. O timeout de leitura não é um limite de duração total do stream.
- F3 requer polling, armazenamento temporário e tratamento explícito de jobs falhos; a semântica de entrega é at-least-once, não exactly-once.
- Os contratos HTTP podem evoluir sem trocar a capability lógica, mas alterações de modo exigem atualização de testes e documentação.

## Evidência

- Rotas e implementação: `app/helpdesk/asgi.py` (`/tickets/classification`, `/tickets/reply-suggestion`, `/tickets/extraction` e rotas de relatório); módulos `app/helpdesk/classification.py`, `suggestion.py`, `extraction.py` e `report.py`.
- Integração única com gateway: `app/helpdesk/gateway_adapter.py` (`complete`/`stream`) e `app/helpdesk/ports.py`.
- Limites: `gateway/config.yaml` (`ticket.classify` 2 s/12 s; `ticket.extract` 13 s/15 s; limite compartilhado de streaming 22 s); `gateway/service.py` aplica deadline total às chamadas e streams.
- Contratos testados: `tests/unit/test_asgi_contracts.py` (`test_async_report_contract_replaces_legacy_post_and_uses_public_urls`, `test_async_report_status_exposes_failure_reason_and_result`, `test_reply_stream_uses_chunk_payload_and_terminal_event`, `test_reply_stream_reports_midstream_failure_without_leaking_provider_error`, e testes de sanitização de inferência); `tests/unit/test_gateway_policy.py` cobre as políticas e o timeout de extração.
- Evidência de carga F3: `metrics/results/f3-state-compose-20261223-r5.json` e ADR `0003`; evidência pareada do provider fake para as quatro capacidades: `provider-fake-mini-large-20261227.json`.
