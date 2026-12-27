# 0004. Limite a política deste desafio ao piloto local simulado

- Status: aceita
- Data: 2026-12-27
- Nível: corporativa

## Contexto

O requisito do desafio exige que o fluxo de avaliação rode sem provider real nem serviço externo, e proíbe mudanças em `provider-fake/`, `edge/` e `data/`. A entrega usa dados sintéticos e configura credenciais falsas do provider. Isso delimita o que pode ser concluído neste repositório; não constitui uma política de contratação, privacidade ou uso de IA da iFood como um todo.

## Opções consideradas

1. Integrar providers reais para aproximar o comportamento de produção, contrariando a restrição de independência externa e introduzindo credenciais e dados fora do ambiente local.
2. Usar somente o `provider-fake` e dados sintéticos, com chamadas da aplicação mediadas pelo gateway.
3. Chamar o `provider-fake` diretamente da aplicação para simplificar a execução local, contornando a separação arquitetural exigida.

## Decisão

Para este desafio e seus ensaios locais, usar exclusivamente o `provider-fake` com dados sintéticos; toda chamada de modelo originada em `app/` passa pelo gateway. Esta decisão tem escopo restrito ao artefato e não autoriza uso de provider, dado, credencial ou fluxo em produção nem representa uma política corporativa geral.

## Consequências

- O cenário é local, reproduzível e não depende de provider real ou serviço externo.
- As respostas do provider simulado não demonstram qualidade, segurança, latência, preço ou equivalência de modelos reais.
- Uma adoção fora do desafio exige decisões próprias de provider, dados, privacidade, segurança, credenciais, custos e operação; este ADR não as antecipa.
- Permanecem válidas as fronteiras do desafio: não alterar `provider-fake/`, `edge/` ou `data/`, e manter as credenciais de provider fora do serviço `app`.

## Evidência

- `README.md`, requisito 7 e restrições não negociáveis, define o uso independente de provider real/serviço externo e as fronteiras de arquivos.
- `compose.yaml` injeta as chaves fake no serviço `gateway`; a aplicação recebe URL e chave do gateway.
- `gateway/config.yaml` nomeia os modelos como `gpt-fake-large` e `claude-fake-large`.
- `docs/adr/provider-fake-mini-large-20261227.json` identifica dados sintéticos e explicita que os resultados caracterizam somente o provider fake.
