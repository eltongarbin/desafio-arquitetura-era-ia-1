# 0001. Não inferir estabilidade da zona de dor

- Status: aceita
- Data: 2026-12-22
- Nível: software

## Contexto

A ferramenta `scripts/architecture_metrics.py` mede dependências internas e abstrações por componente. A regra adotada para a zona de dor é estrita: `A < 0,5`, `I < 0,5` e `D >= 0,5`. Ela descreve uma condição estrutural do grafo de imports e da proporção de abstrações reconhecidas; não mede diretamente estabilidade semântica, volatilidade de requisitos ou risco de mudança.

As medições reproduzidas mostram:

- Em `v1-coupled` e `main`, `config`, `llm` e `schemas` atendem aos três critérios.
- No snapshot staged de `v2-decoupled`, `schemas` e `tickets` atendem aos critérios. `config` e `ports` têm `A = 0,50`, portanto não atendem a `A < 0,5`; componentes com `I = 0,50` também não atendem a `I < 0,5`.
- Não há ADR aceito que justifique tratar `config` ou `schemas` como estáveis por natureza. Este ADR registra a decisão de software sobre a interpretação da zona de dor; ele não concede exceções de estabilidade.

## Opções consideradas

1. Tratar componentes presumidos estáveis por natureza como exceções à classificação, sem evidência registrada.
2. Tratar toda ocorrência na zona de dor como ordem automática de refatoração.
3. Usar a zona de dor como sinal quantitativo para revisão arquitetural, sem inferir estabilidade ou determinar uma refatoração automaticamente. Registrar em ADR qualquer decisão de estabilidade ou exceção, com evidências e consequências.

## Decisão

Adotamos a terceira opção. A zona de dor é um sinal para revisão, não uma afirmação de que o componente seja instável, nem uma ordem automática de refatoração. Também não se deve presumir que um componente é estável por natureza, nem excluí-lo da regra, sem decisão explícita sustentada por evidências.

Aplicamos os limites documentados estritamente. Em particular, `A = 0,50` não satisfaz `A < 0,5`, e `I = 0,50` não satisfaz `I < 0,5`. Qualquer alteração futura dos limites ou política de exceções deverá ser registrada em ADR, com contexto, justificativa, consequências e forma de verificação.

## Consequências

- Os resultados podem sinalizar componentes para análise, mas não justificam isoladamente sua reescrita ou uma conclusão sobre sua estabilidade semântica.
- Exceções e afirmações de estabilidade passam a exigir justificativa verificável, em vez de depender de uma presunção.
- A classificação pode mudar quando o grafo de imports ou as abstrações mudarem; resultados de revisões diferentes devem ser comparados usando a mesma definição dos indicadores e os limites acima.

## Evidência

- Definições e cálculo: `scripts/architecture_metrics.py`.
- Resultados: `metrics/results/v1-coupled.csv`, `metrics/results/v2-decoupled.csv` e `metrics/results/main.csv`.
- Revisões: `v1-coupled.revision` contém o commit `40d29e04b1cb4dcb6d7022f18b4db1b12c349349`; `main.revision` contém o commit `a1aedd76fc046077edc71c11222f3f999d3e1433`; `v2-decoupled.revision` está marcado `tree:57f3dce819fdb1370e854dd66b05e03314f4a52f`, SHA da subárvore staged `app/helpdesk/` medida (não é SHA de commit ou tag). A tag v2 não foi localizada e a medição permanece provisória.
- Para verificar a classificação, confira as linhas de `config`, `llm` e `schemas` nos CSVs de v1/main, e `config`, `ports`, `schemas` e `tickets` no CSV do snapshot staged de v2.
