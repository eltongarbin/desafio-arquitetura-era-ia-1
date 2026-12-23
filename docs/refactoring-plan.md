# Plano de refatoração — helpdesk com gateway de IA

**Estado deste documento:** plano e auditoria de evidências; não é um registro de piloto concluído.

**Última verificação das evidências citadas:** 2026-12-22.

## 1. Objetivo e regra de evidência

Este plano organiza a evolução arquitetural do helpdesk sem confundir quatro coisas diferentes: estrutura de imports, código/configuração presentes no checkout, testes isolados e comportamento medido pela borda do Compose. Uma evidência de uma categoria não substitui outra. Em particular, métricas de acoplamento não demonstram latência, qualidade do modelo, disponibilidade do gateway nem sucesso de um piloto.

Os indicadores são os definidos em [`docs/metrics/README.md`](metrics/README.md): `Ca` (dependências internas que importam o componente), `Ce` (dependências internas importadas pelo componente), `I = Ce / (Ce + Ca)`, `A` (proporção de classes reconhecidas como `Protocol` ou `ABC`) e `D = |A + I - 1|`. O ADR 0001 estabelece que a zona de dor exige simultaneamente `A < 0,5`, `I < 0,5` e `D >= 0,5`. Essa classificação é um sinal para revisão, não uma conclusão de instabilidade nem uma ordem automática de refatoração.

### Legenda

- **Confirmado no código/configuração:** inspecionado no checkout; ainda não é necessariamente uma observação de runtime.
- **Observado:** execução documentada com contexto e resultado.
- **Provisório:** consta de um artefato cuja revisão/proveniência não permite tratá-lo como medição de uma tag imutável.
- **Pendente:** falta executar ou reconciliar a evidência necessária.

## 2. Estado verificado e lacunas

| Item | Estado | Evidência e limite |
|---|---|---|
| Fronteira de inferência | **Confirmado no código/configuração.** As features usam capacidades lógicas através de `InferencePort`/`GatewayAdapter`; o app não precisa selecionar diretamente o provider físico para cada feature. | `app/helpdesk/ports.py`, `app/helpdesk/gateway_adapter.py`, módulos de feature e `gateway/config.yaml`. Isso confirma a estrutura do checkout, não a existência de uma tag publicada. |
| Runtime selecionado pelo Compose | **Confirmado no código/configuração.** `compose.yaml` inicia `helpdesk.sync_runtime:app`. `app/helpdesk/asgi.py` é uma entrada alternativa e seus testes não provam que ela esteja servida pelo Compose. | [`docs/diagnostics/current-architecture.md`](diagnostics/current-architecture.md), seção “Runtime efetivamente selecionado”. Não anunciar SSE ou `202 Accepted` com base somente no módulo ASGI. |
| Gateway | **Implementação presente; operação parcialmente não verificada.** Há resolução de capacidades, ledger em memória, limites, retry/backoff, deadline e caminhos de streaming no código do gateway. | `gateway/service.py` e `gateway/config.yaml`. O serviço usa por padrão a URL e chaves fake (`provider-fake`, `FAKE_OPENAI_KEY` e `FAKE_ANTHROPIC_KEY`); portanto, o código/configuração local não comprova credenciais ou destinos de produção. Testes unitários de política não comprovam resultado pela borda. |
| Tag `v2-decoupled` | **Pendente / não localizada.** A revisão não encontrou a tag no repositório local nem no `origin` configurado. Isso não permite concluir se ela existe em algum remoto não configurado. | Sem uma referência imutável confirmada, não afirmar que a tag foi publicada, que representa este snapshot ou que passou a caracterização. |
| Métricas com rótulo `v2-decoupled` | **Provisórias, com snapshot staged identificado.** `metrics/results/v2-decoupled.csv` coincide com o cálculo feito sobre a subárvore staged `app/helpdesk/`; `metrics/results/v2-decoupled.revision` registra `tree:57f3dce819fdb1370e854dd66b05e03314f4a52f`, a tree SHA dessa subárvore. Não é SHA de commit nem de tag. | Não usar o CSV como resultado de uma tag nem como comparação oficial antes/depois do piloto. |
| Proveniência dos artefatos | **Históricos reconciliados em 2026-12-22; snapshot staged v2 identificado, mas ainda não commit-backed.** Em `docs/metrics/` e `metrics/results/`, `v1-coupled` resolve para `40d29e04b1cb4dcb6d7022f18b4db1b12c349349` e `main` para `a1aedd76fc046077edc71c11222f3f999d3e1433`. Os CSVs históricos coincidem com a regeneração e os SVG/HTML foram atualizados com o renderer atual. `metrics/results/` é o conjunto canônico; `docs/metrics/` é o espelho histórico. O marcador v2 corresponde à subárvore staged `app/helpdesk/`, mas não a uma ref imutável de commit/tag. | A falha inicial de leitura de `docs/metrics/main.csv` não se repetiu: o arquivo foi lido e regenerado nas duas saídas. A reconciliação histórica e a identificação do snapshot staged não validam uma tag v2 nem substituem o piloto. |
| Zona de dor no snapshot staged | **Provisória.** No CSV rotulado `v2-decoupled`, `schemas` (`Ca=6, Ce=0, I=0, A=0, D=1`) e `tickets` (`Ca=1, Ce=0, I=0, A=0, D=1`) satisfazem os três limites estritos. `config` e `ports` têm `A=0,50` e não satisfazem `A < 0,5`. | A conclusão aplica-se somente aos valores do snapshot, não a uma tag validada. Não presume que `tickets` ou `schemas` devam ser reescritos. |
| Piloto de um componente | **Não confirmado.** Não há registro verificável de um piloto arquitetural com medição comparável antes/depois, revisão subsequente do plano e aceitação/rejeição da saída de um agente de refatoração. | O 504 mensal histórico da v1 é uma motivação e um dado histórico, não o “antes” de um piloto da arquitetura atual. |
| Medições atuais pela borda | **Parcialmente pendentes.** A caracterização HTTP teve 8 testes aprovados contra uma pilha Compose isolada deste checkout (registro em `docs/diagnostics/current-architecture.md`). A suíte unitária completa executada contra o snapshot staged passou: 39 testes, com 98 warnings de depreciação. Uma tentativa posterior de iniciar a pilha isolada para o piloto mensal falhou por erros de I/O no armazenamento de blobs do Docker/containerd; nenhum cleanup ou restart foi feito. | Ainda faltam medições atuais de latência/primeiro byte por rota, relatório mensal comparável antes/depois, retry/fallback sob falha e rejeição por cotas. Os 8 testes registrados não substituem essas evidências. |

O ADR 0001 foi corrigido nesta revisão: agora diz que não há ADR aceito que conceda exceções de estabilidade a `config` ou `schemas`, sem afirmar que o diretório contém somente o template.

## 3. Priorização e componentes-alvo

O piloto proposto é `report`, por ser a feature ligada à dor operacional histórica mais concreta: a sonda mensal síncrona da v1 recebeu HTTP 504 enquanto o trabalho ainda continuava no app. A medição inicial registrou 29,638 s; uma reprodução isolada posterior registrou primeiro byte em 30,012654 s e tempo total de 30,013777 s. São execuções distintas, não números intercambiáveis. A escolha não deriva de uma alegação de que `report` esteja na zona de dor: no CSV provisório do snapshot, `report` aparece com `Ca=2, Ce=3, I=0,60, A=0, D=0,40`, fora da regra estrita. O piloto deve demonstrar uma mudança arquitetural mensurável e manter o contrato aplicável; não se deve adicionar abstrações sem justificativa apenas para alterar `A` ou `D`.

| Componente | Prioridade e estratégia | Critério estrutural de pronto, após validar a referência-base |
|---|---|---|
| `report` | **Piloto proposto.** Delimitar a orquestração do relatório e suas dependências internas; manter a chamada de inferência na porta/capacidade lógica, sem SDK, provider, modelo físico ou credencial de provider no módulo. Separar agregação pura do fluxo de execução somente se isso reduzir uma dependência real e preservar o contrato. | Medir o mesmo vetor `(Ca, Ce, I, A, D)` antes/depois. Meta proposta: reduzir `Ce` em pelo menos 1 em relação ao baseline imutável validado, sem aumentar `Ca`; confirmar que o módulo não importa cliente/provider físico. Se a inspeção revelar que a redução exigiria uma abstração artificial ou quebraria o contrato, interromper o piloto e registrar a revisão do critério antes de ampliar o escopo. O valor provisório `Ce=3` do snapshot não é baseline aceito. |
| `schemas` | **Alvo posterior, condicionado à evidência.** Mapear quem importa os schemas. Se contratos HTTP e tipos internos tiverem razões de mudança distintas, separar os módulos de forma estreita e migrar consumidores para o contrato apropriado; não herdar de `Protocol` apenas para melhorar o indicador `A`. | Medir o mesmo vetor no ref validado. Meta proposta: reduzir `Ca` em pelo menos 1 em relação ao baseline validado, sem aumentar `Ce`, com suíte de caracterização sem alterações de comportamento. Se a separação não tiver justificativa semântica, registrar a decisão de não refatorar. |

`tickets` será revisado como sinal, não incluído no escopo inicial: o snapshot mostra somente um importador (`Ca=1`) e nenhum `Ce`, mas isso não prova defeito arquitetural. `config` e `ports` também não serão escolhidos só por proximidade do limite: `A=0,50` não satisfaz a desigualdade estrita do ADR. Qualquer novo alvo exige uma justificativa que combine a inspeção de dependências, o objetivo de negócio e uma meta mensurável definida antes da mudança.

## 4. Piloto: protocolo, baseline e comparação

**Estado atual: não executado ou não demonstrado pelas evidências disponíveis.** Antes de alterar o piloto, registrar neste documento os valores e metadados do baseline. A medida histórica da v1 deve permanecer identificada como histórica e separada:

- V1 (execuções históricas distintas): a medição inicial registrou HTTP 504 em 29,638 s (`docs/diagnostics/v1-coupled.md`, tabela inicial); a reprodução isolada posterior registrou HTTP 504, primeiro byte em 30,012654 s e total em 30,013777 s. Na reprodução posterior, `/admin/calls` ainda mostrou uma chamada `topics` pendente 11 s depois, e a app foi reiniciada após a captura para interromper o trabalho. Fontes: `docs/diagnostics/v1-coupled.md` e `docs/diagnostics/current-architecture.md`.
- Runtime atual: o Compose seleciona `sync_runtime`; a presença de processamento em lotes e de handlers assíncronos separados é evidência de código, não uma medição de resultado mensal atual.

### Registro obrigatório antes/depois

Preencher os campos abaixo somente com a referência imutável e a execução efetivamente usadas. Não substituir valores ausentes por estimativas ou pelo CSV staged.

| Campo | Antes do piloto | Depois do piloto |
|---|---|---|
| Commit SHA / tag imutável e `.revision` correspondente | **Pendente** | **Pendente** |
| SHA e versão do script de métricas; CSV completo arquivado | **Pendente** | **Pendente** |
| `report`: `Ca`, `Ce`, `I`, `A`, `D` | **Pendente; medir contra baseline reconciliado** | **Pendente; medir sobre commit do piloto** |
| Caracterização HTTP e testes relevantes (com comando, ambiente e resultado) | **Pendente** | **Pendente** |
| Borda: status HTTP, duração, `Content-Type`, primeiro byte/chunks e corpo | **Pendente; execução mensal atual** | **Pendente; mesma carga e configuração** |
| `/admin/calls`: providers/modelos/tarefas, tentativas e estados | **Pendente** | **Pendente** |
| Configuração/estado de falhas e cotas | **Pendente; registrar sem expor segredos** | **Pendente; repetir exatamente o cenário** |
| Decisão | **Pendente** | **Pendente: aceitar, rejeitar ou revisar** |

### Procedimento reproduzível

1. Resolver e registrar os SHAs de commit das três referências imutáveis (`v1-coupled`, `v2-decoupled` e `main`). Enquanto a tag v2 não estiver disponível e sua árvore não estiver validada, marcar essa etapa como bloqueada; não substituir a tag por `HEAD`, por uma tree SHA ou por um diretório de trabalho.
2. A reconciliação histórica dos `.revision` em `docs/metrics/` e `metrics/results/` foi concluída: `v1-coupled` → `40d29e04…`, `main` → `a1aedd76…`; CSVs conferidos e `metrics/results/` documentado como canônico. O `.revision` v2 identifica agora `tree:57f3dce819fdb1370e854dd66b05e03314f4a52f`, SHA da subárvore staged `app/helpdesk/`. Para uma comparação v2 oficial, ainda é necessário localizar/validar a tag e gerar o `.revision` commit-backed por refs imutáveis; o marcador `tree:` não substitui commit/tag.
3. Usar o mesmo script, versão e ambiente para as medições estruturais:

   ```sh
   ./scripts/generate_architecture_metrics.sh \
     v1-coupled v1-coupled \
     v2-decoupled v2-decoupled \
     main main
   ```

   Conferir que cada `.revision` gerado contém o commit resolvido do ref nomeado e arquivar CSV e gráfico. A rotina é estrutural: não é um benchmark de runtime.
4. Para o piloto de `report`, executar a mesma solicitação mensal pela borda `localhost:8000` nos dois estados, com a mesma configuração normal do provider fake, registrando status, duração, corpo/resultado completo, estado do serviço, `Content-Type`, primeiro byte e `/admin/calls`. Antes da execução, registrar também a carga e o reset do provider fake. Não usar serviço/provider compartilhado para cenários de falha.
5. Executar as suítes de caracterização e os testes pertinentes, registrando comando, versão de Python, ambiente, total de testes e resultado. Testes unitários não substituem as observações pela borda.
6. Preencher a tabela anterior, comparar com os critérios definidos na seção 3 e fazer uma revisão do plano. Qualquer mudança de meta deve ser registrada com a evidência que a motivou, sem alterar retroativamente o critério do piloto já executado.

A coleta mensal atual não está registrada. A tentativa mais recente de subir a pilha isolada para o piloto foi bloqueada por erros de I/O em blobs do Docker/containerd antes da chamada HTTP; ela não produziu resultado de app. O 504 da v1 continua sendo evidência histórica; não é permitido afirmar que a implementação atual resolveu o problema até que as execuções pré e pós-piloto estejam capturadas e comparadas.

## 5. Revisões do plano

### Revisão 0.1 — priorização por evidências, 2026-12-22

**Ponto de partida:** escolher os alvos exclusivamente pela classificação de zona de dor do CSV chamado `v2-decoupled` e tratar cada ocorrência como ordem de refatorar.

**Mudança:** propor `report` como piloto, reservar `schemas` como alvo estrutural posterior e não escalar para `tickets` sem inspeção adicional. A decisão combina a observação histórica do 504 mensal pela borda com o CSV staged: `report` não atende à regra estrita, enquanto `schemas` e `tickets` a atendem nesse snapshot. Isso evita usar a métrica como substituto de impacto operacional e evita presumir que um componente de baixa dependência precise de abstração.

**Limite:** esta é uma revisão do plano baseada na medição estrutural disponível e na observação histórica, não uma revisão resultante de um piloto executado. A proveniência do snapshot CSV v2 foi reconciliada com a subárvore staged `app/helpdesk/` identificada por `tree:57f3dce819fdb1370e854dd66b05e03314f4a52f`; os valores continuam sem autorizar uma conclusão sobre uma tag ou um baseline imutável. A revisão pós-piloto continua pendente.

| Revisão | Evidência | Mudança | Situação |
|---|---|---|---|
| 0.1 | 504 histórico da v1; snapshot staged v2 com `report` fora e `schemas`/`tickets` dentro da regra estrita | Priorizar `report` como candidato a piloto; não refatorar `tickets` automaticamente; manter `schemas` como alvo condicional | Registrada como revisão pré-piloto; validar tag/proveniência commit-backed e executar piloto ainda pendente |
| Correção administrativa de proveniência, 2026-12-22 | Recálculo confirma o CSV v2 contra `app/helpdesk/` staged; `tree:57f3dce819fdb1370e854dd66b05e03314f4a52f` identifica essa subárvore | Atualizar `.revision` e referências documentais; sem alterar critérios, metas ou a estratégia do piloto | **Correção de registro apenas; não é revisão pós-piloto** |
| Pós-piloto | Comparação da seção 4 | Registrar o que mudou e por quê com base nos valores medidos | **Pendente** |

## 6. Handoff e aceitação por agente de IA

**Handoff de refatoração: não confirmado/executado.** A existência de código refatorado no checkout ou o uso de um agente para planejar/documentar não demonstra que um agente recebeu a tarefa de refatorar o piloto nem que sua saída foi avaliada. Preencher este registro após um handoff real:

- **Agente e sessão/referência da tarefa:** pendente.
- **Escopo entregue:** somente o componente `report`, os arquivos permitidos e as exclusões explícitas (sem mudança de rotas, payloads ou modos de resposta da v2; sem mexer no gateway/providers ou em outros componentes sem nova aprovação): pendente.
- **Contexto e entradas entregues:** este plano, baseline reconciliado, ADR 0001, contrato de caracterização e estratégia/meta aprovada: pendente.
- **Como a saída foi avaliada:** executar a caracterização e testes relevantes; recalcular métricas pelo mesmo script e comparar o vetor completo; observar a borda nas condições descritas na seção 4: pendente.
- **Decisão humana de aceite/rejeição e justificativa ligada às evidências:** pendente.

O agente não deve aceitar a própria saída com base apenas em explicação textual. Uma métrica pior que a meta, uma quebra de caracterização ou evidência de runtime insuficiente resulta em rejeição ou revisão explícita; não em alegação de sucesso.

## 7. Critérios de conclusão do plano

O trabalho só pode ser reportado como concluído quando todos os itens abaixo estiverem preenchidos com evidência verificável:

- tag `v2-decoupled` localizada e validada contra seu commit; caracterização executada nessa referência, sem divergência dos contratos exigidos;
- proveniência histórica de `v1-coupled`/`main` reconciliada; snapshot v2 identificado por tree SHA da subárvore staged, mas medição v2 commit-backed e comparação de refs imutáveis com o mesmo script ainda pendentes;
- piloto de exatamente um componente com baseline antes e depois comparáveis, critérios definidos previamente, testes e execução de borda registrados;
- ao menos uma revisão do plano fundamentada em medição ou piloto, incluindo mudança e justificativa. A revisão 0.1 acima está registrada como pré-piloto e não substitui a revisão pós-piloto;
- handoff real para agente de refatoração e decisão de aceite/rejeição apoiada por testes, métricas e comportamento observado;
- nenhuma alegação de produção, streaming, processamento assíncrono, fallback bem-sucedido, rejeição por orçamento/limite ou ausência de 504 sem a evidência correspondente.

Até que as pendências sejam resolvidas, a formulação correta é: **a estrutura do gateway e o snapshot staged de métricas existem; a proveniência histórica de `v1-coupled`/`main` foi reconciliada e o snapshot v2 está identificado por `tree:57f3dce819fdb1370e854dd66b05e03314f4a52f` para a subárvore staged `app/helpdesk/`, mas a tag v2 e uma medição v2 commit-backed não foram confirmadas; o piloto arquitetural e as comparações atuais de runtime continuam pendentes.**
