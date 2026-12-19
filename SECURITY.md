# Política de segurança

## Reportar uma vulnerabilidade

**Não abra issue pública.** Use o recurso *Report a vulnerability* na aba
Security do repositório (GitHub Security Advisories), ou contate o mantenedor
pelo perfil do GitHub.

Inclua: versão/commit, o que acontece, o que deveria acontecer, e passos para
reproduzir. Se puder, um teste que falha.

Prazo de resposta: 7 dias para acusar recebimento. Correções de severidade alta
têm prioridade sobre qualquer feature.

## Modelo de ameaça deste projeto

Este software existe para processar logs que **contêm segredos**. Os segredos
são o ativo a proteger.

### Em escopo

| Risco | Onde |
|-------|------|
| Segredo vazar para artefato persistido | `record.json`, `*.classificacao.json`, `*.handoff.json` — todos no PVC compartilhado |
| Segredo vazar para canal externo | payload enviado a Google Chat/Jira/Slack/Email/Teams |
| Padrão de redação insuficiente | `PADROES_SENSIVEIS_DEFAULT` em `shared/src/agent_shared/utils.py` |
| Segredo em log do próprio agente | loggers JSON que vão para Loki |
| Execução arbitrária via payload | desserialização de JSON do PVC |

### Fora de escopo

- Segurança do cluster (microk8s) e do registry de imagens: responsabilidade de
  quem opera.
- Confidencialidade do PVC em si: quem tem acesso ao volume lê tudo.
- Ataque a partir de um agente comprometido: os agentes confiam uns nos outros
  (ver ADR 002); isolamento de rede está na ADR 004.

## Controles existentes

- **Redação antes de persistir**: o bruto só é lido em memória pelo Redator; o
  `record.json` guarda `metadata["bruto_ref"]`, nunca o conteúdo.
- **Ciclo de vida do bruto (S-02)**: o Redator **apaga o bruto** logo após
  publicar o `_limpo.txt`. Em falha de processamento, o bruto vai para
  `<STATE_DIR>/quarentena/` (mesmo PVC, dir separado) e é expirado por
  `RETENTION_DAYS` (default: mantém até a limpeza ligada; `0` = para sempre).
  O `_limpo.txt` é a única cópia persistida em `/data/out`.
- **Ingest fail-closed (S-04)**: em `INGEST_ENV` diferente de `local`, o
  receiver HTTP recusa subir sem `INGEST_AUTH_TOKEN` (o pod não fica Ready).
  Rate limit e timeout de leitura (408) no handler. O rate limit é **ligado
  por padrão em produção** (B-29): fora de `local`, sem env explícita, o
  processo sobe com 120 req/60s por IP (429 ao exceder); `INGEST_RATE_MAX=0`
  desliga por escolha explícita — o kustomize base declara `120/60`, o chart
  expõe `ingest.rateMax`/`rateWindow` e o compose dev declara o `0`.
- **Leases entre réplicas (S-03)**: disputa por `rename` só entrega o lease a
  um vencedor; lease sem `dono.json` só é tomável após carência (5s);
  `liberar()` confere o dono; leases são renovados durante processamentos
  longos (`_RenovadorLease`).
- **LLM desligado por padrão**: `EspecialistaConfig.usar_llm = False` na
  biblioteca e nos manifests; ligar é escolha explícita por ambiente.
- **Extras opcionais não instalados por padrão**: `slack`/`jira`/`ml`/`llm` são
  extras; a imagem base não os traz (ver `Dockerfile` de cada agente).
- **Secrets via `secretKeyRef`**, com valores vazios nos manifests do kustomize.
- **CI**: actions fixadas por SHA, `permissions` mínimas, gitleaks + pip-audit
  bloqueando o build (ver `tests/integration/test_ci_seguranca.py`).
- **Imagens**: cada imagem é construída **sem publicar** e varrida pelo Trivy
  (CVE crítico/alto com correção disponível bloqueia o fluxo; ver o job
  `scan-images` do `ci-cd.yaml`). Gitleaks e Trivy rodam via **binário
  oficial fixado por checksum SHA-256** no workflow (não via action): a
  gitleaks-action exige license em repos de organização, e em 03/2026 as
  tags do trivy-action foram envenenadas com um credential stealer — a
  âncora de confiança é o checksum, não um wrapper atualizável.
- **Sem `eval`/`exec`/`pickle`**: só `json` em todo o fluxo.

## Se um segredo vazar

1. Rotacione o segredo primeiro — o código é secundário.
2. Se vazou para um destino externo, apague a mensagem/ticket.
3. Abra um advisory privado descrevendo o caminho.
4. Corrija o padrão de redação e **adicione um teste de regressão** com o
   formato exato do segredo (sintético, jamais o valor real).
