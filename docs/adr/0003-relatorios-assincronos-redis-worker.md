# 0003. Desacople relatórios assíncronos com Redis e worker

- Status: aceita
- Data: 2026-12-27
- Nível: software

## Contexto

O caminho assíncrono F3 separa o aceite HTTP do cálculo do relatório. No Compose atual, `helpdesk.asgi:app` atende a API, Redis é obrigatório para a aplicação e o serviço `report-worker` processa a fila separadamente. O endpoint de submissão responde HTTP 202 com `Location` e `Retry-After`; a consulta de job pendente retorna HTTP 200; ao concluir, a consulta de status responde HTTP 303 para o recurso de resultado, cujo GET retorna HTTP 200. O endpoint de resultado responde HTTP 409 se o job ainda não estiver concluído ou terminou com falha.

O store usa Redis Streams e consumer group, além de estado indexado de job. Scripts Lua agrupam operações de admissão, publicação e atualização que precisam ser atômicas. O worker é single-slot por processo, atualiza lease/heartbeat, pode reclamar mensagens stale e persiste estado/resultados antes do ACK. Até oito lotes paralelos são executados dentro do cálculo do relatório; isso não significa oito jobs simultâneos por worker.

A semântica de entrega é at-least-once, não exactly-once. O token de tentativa/fencing impede que um worker obsoleto publique estado após perder o lease, mas não desfaz uma chamada já enviada ao provider. Se o processo falhar depois da inferência e antes da persistência, a recuperação pode repetir trabalho e custo. Falhas comuns do provider são marcadas como terminais; reclaim de mensagem stale não é uma política geral de retry dessas falhas.

Os limites atuais são oito jobs ativos, deadline de 58 s, retenção de estado terminal por 600 s e até 256 jobs terminais. O stream é aparado aproximadamente para 10.000 entradas quando o worker não encontra mensagem nova. Esses limites não representam retenção indefinida. O código também possui store em memória para execução sem Redis obrigatório, mas esse fallback é process-local e não sobrevive a restart; Compose define Redis como obrigatório.

O Compose usa Redis 7.4 com AOF (`appendonly yes`, `appendfsync everysec`) e volume nomeado. A política `everysec` não é uma promessa de zero perda em falha abrupta. A comparação síncrona histórica v1→v2 é outro runtime e outro experimento; suas quatro respostas HTTP 504 continuam falhas do critério HTTP 200 e não são reclassificadas pela validação F3.

## Opções consideradas

1. Manter o relatório síncrono na requisição HTTP. Evita fila e estado de job, mas mantém o trabalho longo acoplado ao timeout da conexão e da borda.
2. Usar fila e estado em memória no processo da aplicação. É simples para execução local, mas não coordena instâncias separadas nem preserva jobs após restart do processo.
3. Usar Redis compartilhado com Streams/consumer group, estado de job e worker separado. Permite aceite rápido e recuperação observada em reinícios graciosos, ao custo de operar Redis, fila, leases, retenção e semântica at-least-once.

## Decisão

Mantemos F3 como fluxo assíncrono com Redis compartilhado e worker separado no Compose. A submissão grava estado e mensagem de forma atômica; o cliente acompanha o job pelo contrato HTTP de 202/polling/303/resultado. A implementação oferece entrega at-least-once com fencing de publicação e recuperação de mensagens stale, sem prometer exactly-once nem retry geral de falha do provider. O Redis Compose com AOF e volume nomeado é uma configuração local de persistência testada em reinícios graciosos, não uma declaração de durabilidade de produção. O fallback em memória não é equivalente e não deve substituir Redis no Compose.

## Consequências

- O cálculo não mantém a requisição original aberta durante a inferência; clientes precisam armazenar o `Location` e consultar o estado até a conclusão ou falha.
- Redis, worker, healthchecks, limites de admissão, lease/heartbeat, fencing e política de retenção passam a fazer parte da operação do serviço. Um processo worker continua processando um job por vez; paralelismo de lotes do relatório é um limite separado.
- A saturação e o deadline limitam o trabalho, mas jobs terminais e mensagens não ficam armazenados indefinidamente. Consumidores devem tratar estados de falha e repetição de trabalho sem supor exatamente uma chamada ao provider.
- AOF `appendfsync everysec` e volume nomeado dão persistência configurada, porém não demonstram tolerância a falha abrupta, zero-loss, alta disponibilidade, backup/restore ou coordenação em produção.
- O teste de restart da aplicação preservou um resultado já concluído. Os testes de job pendente foram feitos com o worker parado e após restart gracioso do worker/Redis; não demonstram sobrevivência de um job em andamento ao restart da aplicação.
- A decisão de usar o fluxo assíncrono F3 não resolve nem altera o resultado da comparação síncrona histórica, nem equivale à decisão humana de aceitar o piloto.

## Evidência

- Entrada e contrato HTTP: `compose.yaml` (app ASGI, Redis requerido, serviço worker, AOF e volume nomeado) e `app/helpdesk/asgi.py` (submissão, polling e resultado).
- Limites e store: `app/helpdesk/report_jobs.py` (limites, estado Redis, scripts Lua, stream, consumer group, claims, fencing e trim); worker: `app/helpdesk/report_worker.py` (single-slot, heartbeat, reclaim e persistência antes do ACK).
- Testes: `tests/unit/test_report_jobs_redis.py` cobre admissão compartilhada, recriação do store, reclaim/fencing, deadline e retenção; `tests/unit/test_report_worker.py` cobre persistência antes do ACK, lease perdido e falha sanitizada.
- `metrics/results/f3-state-compose-20261223-r5.json` registra 17 critérios pass, 0 fail e 0 not applicable. A carga completa usou 5.000 tickets sintéticos/34 lotes/15 tópicos; os probes de recuperação de job pendente usaram um dia sintético de 137 tickets. A execução usou provider fake e Redis reiniciado graciosamente com o mesmo volume nomeado. O resultado concluído permaneceu acessível após restart da aplicação; jobs pendentes foram recuperados após restart gracioso do worker e do Redis. O artefato não prova recuperação de job em andamento após restart da aplicação, falha abrupta de Redis/host/disco, zero perda, HA, backup/restore, qualidade semântica, staging, provider real ou durabilidade de produção.
- A comparação síncrona está registrada separadamente em `metrics/results/report-pilot-transition-20261223-r1.json` e na seção 10 de `docs/diagnostics/current-architecture.md`; seus quatro HTTP 504 permanecem falhas.
