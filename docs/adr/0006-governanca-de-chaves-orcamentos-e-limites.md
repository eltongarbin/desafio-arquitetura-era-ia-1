# 0006. Aplique orçamento e limite de requisições por chave no gateway

- Status: aceita
- Data: 2026-12-27
- Nível: solução

## Contexto

Retry, failover e relatórios em lote podem multiplicar chamadas ao provider. O gateway precisa rejeitar requisições antes da inferência quando a chave excede orçamento ou taxa, sem expor as credenciais do provider à aplicação. Os valores do Compose são controles demonstrativos do desafio, não orçamento corporativo nem limite de produção.

## Opções consideradas

1. Não limitar chaves: simples, porém não oferece controle de admissão nem teto por consumidor.
2. Limitar somente a taxa: contém volume de chamadas, mas não o gasto estimado/observado.
3. Aplicar orçamento e requisições por minuto por chave no gateway, reservando custo antes da chamada e liquidando-o com uso observado quando disponível.

## Decisão

Manter a governança por chave no gateway. A chave da aplicação (`sk-helpdesk-app-0001`) tem teto local de US$ 10,00 e 600 requisições por minuto. Chaves exclusivamente demonstrativas provam a recusa por orçamento (`sk-helpdesk-budget-demo-0001`, teto de US$ 0,000001) e por taxa (`sk-helpdesk-rate-demo-0001`, teto de US$ 5,00 e 1 requisição por minuto). As chaves reais de providers continuam somente no serviço `gateway`; valores fake não devem ser promovidos a segredo de produção.

No Compose, o ledger Redis compartilhado é obrigatório para que limites e reservas não dependam do estado process-local. A recusa é HTTP 429 e ocorre antes de uma chamada upstream. A estimativa reserva o pior custo configurado entre destinos/tentativas; após a resposta, o gateway liquida pelo uso reportado. Em streaming, sem usage confiável, é liquidada a reserva do trabalho tentado.

## Consequências

- Os limites acompanham a chave através do ponto central de inferência e podem rejeitar chamadas antes de gerar custo downstream.
- Redis e sua disponibilidade passam a ser dependência operacional do modo Compose; a configuração de deployment falha fechada quando o ledger requerido não está disponível.
- O limite é por chave e baseado nos preços/configuração locais; não equivale a um teto agregado, mensal, financeiro ou de produção.
- O orçamento pode ser consumido por retries e failover. Reservas conservadoras podem rejeitar trabalho que terminaria abaixo do teto; o uso efetivo do provider pode diferir da estimativa.
- O limite de 600 RPM da chave de app é uma configuração de demonstração e precisa de dimensionamento próprio para qualquer outro ambiente.

## Evidência

- `gateway/config.yaml` declara os três limites locais, os preços dos modelos fake e registra que uma execução completa de F3 com 5.000 tickets custou US$ 8,16 sob aquela configuração.
- `gateway/service.py` (`KeyLedger`, `RedisKeyLedger`, `estimate_cost`, reserva/liquidação e endpoint `/v1/completions`) implementa a admissão e o fail-closed.
- `compose.yaml` exige Redis no gateway e mantém as chaves de provider fora do ambiente de `app`.
- `tests/unit/test_gateway_policy.py` cobre orçamento, taxa, reserva/liquidação e rejeição antes da chamada; os ensaios registrados em `docs/diagnostics/current-architecture.md` verificam as respostas de limite via borda e `/admin/calls`.
