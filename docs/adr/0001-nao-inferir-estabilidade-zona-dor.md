# 0001. Não inferir estabilidade da zona de dor

- Status: aceita
- Data: 2026-12-22
- Nível: software

## Contexto

A ferramenta `metrics/architecture_metrics.py` mede dependências internas e abstrações por componente. A regra adotada para a zona de dor é estrita: `A < 0,5`, `I < 0,5` e `D >= 0,5`. Ela descreve uma condição estrutural do grafo de imports e da proporção de abstrações reconhecidas; não mede diretamente estabilidade semântica, volatilidade de requisitos ou risco de mudança.

As medições reproduzidas mostram:

- No baseline histórico commit-backed de `main` (`a1aedd76fc046077edc71c11222f3f999d3e1433`) e em `v1-coupled`, `config`, `llm` e `schemas` atendem aos três critérios.
- No snapshot histórico de `main` identificado pela árvore `app/helpdesk/` `a11770e8035aa0f793f656d10fa3e2a481196976`, sete módulos atendiam aos três critérios: `classification`, `extraction`, `gateway_adapter`, `ports`, `report`, `report_jobs` e `suggestion`. Esse resultado foi substituído como medição corrente pelo snapshot posterior `tree:c9d1458b64cff7e5d453ef32eca55b184c1cf1c9`, no qual nenhum módulo atende simultaneamente aos três predicados.
- No baseline imutável da tag local `v2-decoupled` (commit `e463d22f70efc50f23b0fedd57fab306eb3a3ebb`), `schemas` e `tickets` atendem aos critérios. `config` e `ports` têm `A = 0,50`, portanto não atendem a `A < 0,5`; componentes com `I = 0,50` também não atendem a `I < 0,5`.
- Não há ADR aceito que justifique tratar os módulos sinalizados como estáveis por natureza. Este ADR registra a decisão de software sobre a interpretação da zona de dor; ele não concede exceções de estabilidade.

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

- Definições e cálculo: `metrics/architecture_metrics.py`.
- Resultados: `metrics/results/v1-coupled.csv`, `metrics/results/v2-decoupled.csv` e `metrics/results/main.csv`.
- Referências e métricas: `v1-coupled.revision` contém o commit `40d29e04b1cb4dcb6d7022f18b4db1b12c349349`; `main.revision` identifica o snapshot medido pela árvore `app/helpdesk/` `tree:c9d1458b64cff7e5d453ef32eca55b184c1cf1c9`, não por commit. O resultado anterior `tree:a11770e8035aa0f793f656d10fa3e2a481196976` foi preservado como `main-a11770.*` histórico. O baseline histórico commit-backed de `main` é `a1aedd76fc046077edc71c11222f3f999d3e1433`. A tag local anotada `v2-decoupled` resolve para `e463d22f70efc50f23b0fedd57fab306eb3a3ebb`. A métrica v2 foi recalculada contra esse commit; o arquivo histórico guardado na tag ainda tem `tree:57f3dce819fdb1370e854dd66b05e03314f4a52f`, SHA da subárvore `app/helpdesk/`, e não de um commit/tag.
- Para verificar a classificação, confira `config`, `llm` e `schemas` na medição commit-backed histórica de v1/main; os sete módulos listados no registro histórico `main-a11770`; a ausência de módulos na zona no `main.csv` atual (`tree:c9d1458…`); e `config`, `ports`, `schemas` e `tickets` no CSV v2 regenerado contra a tag.

## Registro histórico da revisão de `main` (`tree:a11770…`) — 2026-12-24

Na revisão de 2026-12-24, a aplicação estrita dos três predicados ao CSV da árvore `a11770e8035aa0f793f656d10fa3e2a481196976` produziu estas sete ocorrências. A tabela e a avaliação abaixo descrevem apenas aquele snapshot histórico:

| Componente | A | I | D |
|---|---:|---:|---:|
| `classification` | 0,00 | 0,33 | 0,67 |
| `extraction` | 0,00 | 0,33 | 0,67 |
| `gateway_adapter` | 0,00 | 0,40 | 0,60 |
| `ports` | 0,25 | 0,00 | 0,75 |
| `report` | 0,00 | 0,25 | 0,75 |
| `report_jobs` | 0,00 | 0,00 | 1,00 |
| `suggestion` | 0,00 | 0,33 | 0,67 |

`config` não entra na zona porque `A = 0,50`; `llm` não entra porque `I = 1,00`. A revisão dos sete módulos confirmou responsabilidades coesas para as features e para os limites de gateway, inferência e processamento de relatórios; não encontrou um defeito concreto de arquitetura que justifique mudança de código. A ligação mutável de `ports.py` é uma preocupação potencial, mas a revisão não encontrou uso atual que demonstre interferência entre instâncias ou processos.

Nenhuma exceção de estabilidade é concedida por este registro. Em particular, `classification`, `extraction` e `suggestion` são componentes de feature, e `gateway_adapter` é o componente que chama o gateway; a regra de aceitação do README impede que eles sejam exceções. Para o snapshot `tree:a11770…`, a medição e a revisão foram documentadas, mas o critério de não haver componentes não excepcionados na zona de dor estava **não atendido**. Não foi feita refatoração orientada apenas pela pontuação.

## Atualização da medição corrente de `main` — 2026-12-27

A proveniência de `main.revision` e `metrics/results/main.csv` foi corrigida para o snapshot exato `tree:c9d1458b64cff7e5d453ef32eca55b184c1cf1c9`, conforme detalhado em [`docs/metrics/README.md`](../metrics/README.md). Aplicando sem alteração a mesma regra estrita (`A < 0,5`, `I < 0,5`, `D >= 0,5`) a esse CSV, nenhum componente atende simultaneamente aos três predicados. Assim, o critério métrico do README está atendido para esse snapshot, sem exceções; isso não converte a métrica estrutural em evidência de estabilidade semântica, nem substitui os demais gates de execução ou o aceite humano do piloto.
