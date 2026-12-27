# 0002. Defina a resiliência do Gateway por capacidade e limite o fallback SSE

- Status: aceita
- Data: 2026-12-27
- Nível: software

## Contexto

O Gateway recebe capacidades lógicas e escolhe destinos configurados. A política efetiva tem granularidade mista: a ordem dos destinos é definida por capacidade; tentativas e backoff são compartilhados; `ticket.classify` e `ticket.extract` têm overrides de tempo não-streaming. Overrides por capacidade não se aplicam a chamadas streaming.

| Capacidade | Ordem de destinos configurada | Limites específicos |
|---|---|---|
| `ticket.classify` | `openai_large` → `anthropic_large` | 2 s de timeout upstream e 12 s de deadline total, somente não-streaming |
| `ticket.suggest` | `anthropic_large` → `openai_large` | Política compartilhada; usado pelo caminho SSE F2 no runtime ASGI |
| `ticket.extract` | `openai_large` → `anthropic_large` | 13 s upstream e deadline total de 15 s, somente não-streaming |
| `report.topics` | `anthropic_large` → `openai_large` | Política compartilhada |

A política compartilhada configura duas tentativas por destino, backoff de 0,1 s, timeout upstream HTTPX de 18 s e deadline total do Gateway de 22 s. O timeout upstream limita operações de rede; não é, por si só, um deadline de ponta a ponta. No cliente ASGI, `GatewayAdapter.stream` usa timeout HTTPX de 13 s e conexão de 1 s, também como timeout de operação, não como deadline total equivalente ao do Gateway.

Para chamadas não-streaming, falhas de transporte e respostas HTTP 429/5xx são repetíveis; outros 4xx não são repetidos e resultam em resposta sanitizada HTTP 502. Esgotamento de tentativas ou deadline resulta em 503. A configuração não define fallback para modelo menor: os destinos são os aliases `openai_large` e `anthropic_large`. Os nomes de modelo do arquivo local são variantes fake e não demonstram qual modelo ou credencial será usado em produção.

Em streaming, o Gateway não aplica overrides por capacidade e usa os limites compartilhados. O caminho de recuperação é mais amplo que a lista de status repetíveis do caminho não-streaming: falhas do provider/stream capturadas antes de o gerador emitir o primeiro trecho de texto podem acionar retry ou o próximo destino. Depois desse primeiro `yield`, não troca de provider nem concatena outro stream: emite `event: error` no próprio SSE. Esse ponto de corte é a emissão pelo gerador, não uma observação de que os bytes já chegaram ao cliente. A resposta HTTP pode já ter iniciado antes da primeira tentativa; por isso, erros finais do stream são in-band e não podem alterar o status HTTP já enviado. No caminho ASGI de F2, o adaptador converte a falha em `event: error` com mensagem genérica (`A geração foi interrompida`).

## Opções consideradas

1. Usar um único destino e nenhuma repetição para todas as capacidades. Simplifica a política, mas não permite recuperação diante de falhas transitórias de um provider.
2. Manter ordem de destino por capacidade, tentativas/backoff e limites gerais compartilhados, com override de tempo apenas onde há requisito específico; limitar o fallback streaming ao período anterior à emissão do primeiro texto. Não configurar downgrade para modelo menor sem evidência de qualidade.
3. Permitir fallback para modelo menor ou trocar de provider depois de começar a emitir texto. Pode alterar a qualidade/semântica ou produzir uma resposta SSE composta por gerações distintas.

## Decisão

Adotamos a política mista implementada: roteamento e fallback técnico entre destinos configurados por capability; duas tentativas por destino e backoff compartilhado; limites gerais de 18 s/22 s; overrides não-streaming de 2 s/12 s para `ticket.classify` e 13 s/15 s para `ticket.extract`. Os limites gerais e overrides são, respectivamente, timeout de operação upstream/deadline total do gateway. Para streaming, o primeiro trecho de texto yielded pelo gateway encerra a possibilidade de failover. Depois disso, a falha é comunicada como evento SSE in-band, sem troca de provider. Não há fallback configurado para modelo menor.

### Decisão sobre modelo fraco por feature

Nenhuma feature usará `mini` como fallback nesta entrega. A aprovação de um downgrade exigiria avaliação representativa de que o modelo menor atende ao contrato específico da feature e decisão de produto; uma observação determinística por tarefa não é essa avaliação. O resultado pareado abaixo sustenta manter o fail-closed atual e registra explicitamente o que foi observado, sem generalizar qualidade para além da amostra.

| Feature/capability | Decisão para `mini` | Evidência pareada observada no `provider-fake` |
|---|---|---|
| F1 — `ticket.classify` | Não usar `mini`; se os destinos `large` falharem, retornar falha explícita. | Uma entrada sintética: saída JSON idêntica (`payment`, `high`), 43 caracteres em ambos. Não houve regressão observada nesse exemplo, mas uma amostra não valida outras classes ou prioridades. |
| F2 — `ticket.suggest` | Não usar `mini`; se os destinos `large` falharem, retornar falha explícita/evento SSE `error`. | Uma entrada sintética, comparação síncrona no endpoint do provider: `large` 2.402 caracteres/601 tokens/15.828 ms (15,8 s); `mini` 1.066 caracteres/267 tokens/2.081 ms (2,1 s); saídas diferentes. A diferença de comprimento não prova inferioridade semântica nem mede o contrato SSE. |
| F3 — `report.topics` | Não usar `mini`; o job termina em `failed`, sem resultado fabricado, se os destinos `large` falharem. | Entrada sintética com seis tickets: saídas iguais, JSON de 439 caracteres em ambos. Não representa o corpus de 5.000 tickets nem mede qualidade geral de agrupamento. |
| F4 — `ticket.extract` | Não usar `mini`; se os destinos `large` falharem, retornar falha explícita. | A saída `large` identificou pedido `#605065` e produto `fone de ouvido bluetooth`; `mini` confundiu a nota fiscal `123456` com o pedido e retornou produto `null`, divergindo do resultado esperado neste exemplo. |

### Comportamento do fallback técnico quando os destinos `large` falham

| Feature | Comportamento observado com ambos os destinos em `error_500` |
|---|---|
| F1 — `ticket.classify` | HTTP 503 JSON após as tentativas configuradas; `/admin/calls` não registrou chamada `mini`. |
| F2 — `ticket.suggest` | Caminho JSON: HTTP 503. Caminho SSE: HTTP 200 com evento `error` in-band e sem `end`; `/admin/calls` não registrou chamada `mini`. |
| F3 — `report.topics` | `POST` 202; job `failed` com progresso `0/34` e motivo genérico em 1,449 s; resultado HTTP 409. Na execução isolada com teto de US$ 10, `/admin/calls` registrou 16 respostas 500 no total entre os destinos, sem chamada `mini`. |
| F4 — `ticket.extract` | HTTP 503 JSON após as tentativas configuradas; `/admin/calls` não registrou chamada `mini`. O deadline total de 15 s também limita o caso em que o provider não responde. |

A comparação é evidência de comportamento do provider simulado, não uma avaliação de modelos reais nem garantia de qualidade semântica. Os resultados iguais em F1/F3 não demonstram equivalência geral; a resposta menor de F2 não é, isoladamente, prova de pior qualidade. Em F4, a divergência observada demonstra risco concreto para aquela entrada. A decisão conservadora aplica-se a todas as quatro features até que exista avaliação de contrato adequada e aprovação explícita para alterar a política.


## Consequências

- Falhas transitórias podem ser absorvidas por retry ou por outro destino configurado, com aumento possível de latência e chamadas/custo. A ordem de destino não implica equivalência semântica comprovada.
- O timeout geral de 18 s não substitui o deadline total de 22 s. Para F4, os limites específicos são 13 s/15 s; o timeout de transporte do cliente ASGI não substitui o deadline do gateway. Em chamadas não-streaming que ultrapassam o deadline, o gateway retorna erro explícito; o cancelamento da await não prova que uma operação de provider já iniciada em thread foi cancelada.
- No SSE, uma falha antes do primeiro trecho pode acionar retry/failover mesmo que os headers HTTP já tenham sido iniciados. Após o primeiro trecho, o cliente deve tratar `event: error`; não deve esperar que o status HTTP mude nem que outro provider complete o texto.
- O limite é definido pelo `yield` do gerador do Gateway. Não é uma garantia sobre flush, transporte ou recebimento do trecho pelo cliente.
- Esta política descreve a configuração atual e não afirma que todos os controles de retry sejam independentes por feature, nem que a política ou os destinos locais sejam adequados para produção.

## Evidência

- Configuração: `gateway/config.yaml` (`retry`, `capability_policies` e `capabilities`).
- Implementação: `gateway/service.py` (`_capability_policy`, caminho não-streaming e `_stream_response`); `app/helpdesk/gateway_adapter.py` (timeout HTTPX e interpretação de eventos); `app/helpdesk/suggestion.py` (eventos SSE da aplicação).
- Testes: `tests/unit/test_gateway_policy.py` cobre retry/fallback não-streaming, failover antes do primeiro chunk, ausência de failover após a emissão e os limites de F4 13 s/15 s; `tests/unit/test_asgi_contracts.py` cobre a forma dos eventos SSE e a mensagem sanitizada de falha.
- Comparação repetível: `python3 scripts/compare_provider_fake_models.py --base-url http://127.0.0.1:8090`, executado contra um container descartável, isolado e baseado em `provider-fake/`; o script usa quatro entradas sintéticas fixas, reseta `/admin`, chama cada modelo uma vez por feature e exige exatamente oito chamadas registradas. Saída integral: `docs/adr/provider-fake-mini-large-20261227.json`.
- A comparação não é um benchmark de qualidade: uma entrada por F1/F2/F4, seis tickets para F3, sem avaliador humano/ground truth; não caracteriza providers reais nem a latência SSE de F2.
- `metrics/results/f1-sync-compose-20261223-r5.json` registra 4 critérios pass e 0 fail para F1 sob a política efetiva 2 s/12 s. A execução usou provider fake, dados sintéticos e uma cópia isolada de Compose com runtime `helpdesk.sync_runtime:app` e override de healthcheck; não comprova F2 streaming, provider real, qualidade semântica ou staging. Nos casos de timeout, oito chamadas fake ainda estavam pendentes na observação, portanto o resultado não demonstra cancelamento do trabalho upstream.
- Os quatro HTTP 504 da comparação síncrona v1→v2 são evidência histórica separada e continuam falhas do critério HTTP 200; os resultados F1 não os reclassificam. A decisão humana sobre o piloto permanece pendente.
