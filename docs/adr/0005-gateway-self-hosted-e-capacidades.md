# 0005. Centralize o roteamento de modelos no gateway local

- Status: aceita
- Data: 2026-12-27
- Nível: solução

## Contexto

As quatro features precisam de capacidades lógicas estáveis, enquanto provider e modelo físico devem poder ser trocados sem acoplar seus módulos ao protocolo do provider. O requisito também determina que toda chamada de modelo da aplicação passe pelo gateway e que as credenciais fake dos providers não sejam entregues ao serviço `app`.

## Opções consideradas

1. Cada feature chama um provider diretamente e escolhe o modelo físico em código: reduz uma camada, mas distribui protocolo, credenciais e roteamento pela aplicação.
2. Usar um gateway externo gerenciado: preserva o contrato lógico, mas adiciona dependência de serviço externo incompatível com a avaliação local.
3. Executar o gateway no Compose, expor capacidades lógicas à aplicação e manter no gateway o mapeamento para destinos físicos: atende às fronteiras do desafio e centraliza a troca de provider/modelo.

## Decisão

Executar o gateway self-hosted no Compose e fazer a aplicação chamá-lo por `GatewayAdapter`, via a porta de inferência. Os módulos de feature usam capacidades lógicas; somente `gateway/config.yaml` resolve cada capacidade para aliases físicos e ordem de destinos.

| Capacidade lógica | Ordem de aliases físicos | Provider/modelo simulado |
|---|---|---|
| `ticket.classify` | `openai_large` → `anthropic_large` | OpenAI `gpt-fake-large` → Anthropic `claude-fake-large` |
| `ticket.suggest` | `anthropic_large` → `openai_large` | Anthropic `claude-fake-large` → OpenAI `gpt-fake-large` |
| `report.topics` | `anthropic_large` → `openai_large` | Anthropic `claude-fake-large` → OpenAI `gpt-fake-large` |
| `ticket.extract` | `openai_large` → `anthropic_large` | OpenAI `gpt-fake-large` → Anthropic `claude-fake-large` |

Esses aliases e modelos descrevem apenas a configuração simulada atual; não são recomendação nem mapeamento de produção. A política de retry e a decisão sobre `mini` estão registradas em `0002-gateway-resiliencia-fallback-sse.md`.

## Consequências

- A mudança de provider/modelo físico pode ser feita no gateway sem alterar os módulos de classificação, sugestão, relatório ou extração.
- A aplicação passa a depender do contrato e da disponibilidade do gateway; Compose deve manter o gateway pronto antes do fluxo de inferência.
- O gateway concentra roteamento, tradução de protocolo, limites por chave e o acesso às credenciais fake dos providers.
- Os nomes lógicos não garantem equivalência semântica entre providers; falhas e respostas continuam sujeitas aos contratos de cada feature.

## Evidência

- `app/helpdesk/gateway_adapter.py` é o cliente HTTP do gateway; `app/helpdesk/ports.py` define a porta consumida pelos módulos; `app/helpdesk/asgi.py` compõe o adapter.
- `gateway/config.yaml` contém a tabela de aliases, custos locais e ordem das capabilities.
- `gateway/service.py` valida a capability lógica, roteia para os destinos configurados e traduz os contratos OpenAI/Anthropic do provider fake.
- `compose.yaml` separa os serviços `app`, `gateway` e `provider-fake`, sem montar chaves de provider no serviço `app`.
- `tests/unit/test_gateway_policy.py` cobre timeout, retry e failover entre os destinos configurados; `tests/unit/test_asgi_contracts.py` cobre o limite HTTP da aplicação.
