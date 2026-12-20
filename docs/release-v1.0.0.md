# Release v1.0.0 — incident-pipeline

**Tag:** `v1.0.0` · **Data:** 2026-12-20 · **Branch:** `main`
**Changelog completo:** [CHANGELOG.md](../CHANGELOG.md) · **Pendências:** [backlog.md](backlog.md)

> **Versão atual: `v1.0.1`** (patch, 2026-12-20) — corrige o alerta
> `IncidentPipelineSemScrape`, cuja expressão casava zero séries (o `job` do
> alvo é `agent-<componente>`). Nada mais mudou; o conteúdo abaixo vale para a
> 1.0.1 também. Detalhe em [CHANGELOG.md](../CHANGELOG.md#101--2026-12-20).

Primeira versão estável. O `v1.0.0-beta.1` (2026-12-14) fechou o ciclo
completo — ingest → redator → triador → especialista → handoff — rodando
localmente sem credencial. A 1.0.0 fecha o que faltava para chamar de estável:
**um único caminho de deploy**, secret que `apply` não zera, política e timeout
de LLM, monitoramento da própria ferramenta, rate limit do ingest ligado no
processo real e uma exposição de imagem com CVE alto corrigida.

---

## O que está nesta versão

### O caminho do incidente

```
POST /ingest        → REDATOR        → TRIADOR       → ESPECIALISTA    → HANDOFF
POST /alerts/          remove           domínio,        causa raiz +      monta e entrega
  alertmanager         segredos         severidade      solução sugerida  (canal)
(:8081, Bearer)        atômico          confiança       LLM opcional
```

| Componente | Papel | Porta | Garantia |
|---|---|---|---|
| **agent-ingest** | recebe `POST /ingest` e webhook do Alertmanager | 8081 | grava atômico; Bearer fail-closed fora de local; rate limit 120 req/60s por IP |
| **agent-redator** | sanitiza segredos (senhas, tokens, JWT, chaves AWS, URLs de banco) | 8080 | o log bruto **nunca** sai; `record.json` sem conteúdo cru |
| **agent-triador** | classifica domínio, severidade, confiança, ambiguidade | 8080 | heurística calibrável (`PALAVRAS_CHAVE_PATH`) |
| **agent-especialista** | causa raiz, solução, ações | 8080 | LLM opcional (`USAR_LLM`); sem chave cai na base estática |
| **agent-handoff** | entrega no canal configurado | 8080 | retenta em backoff; `HandoffNaoEntregue` em vez de marcar como entregue |

**Canais de saída:** Discord (`CANAIS=discord` é o default), Google Chat, Slack,
Teams, Jira e e-mail. Credenciais vêm do `existingSecret` — o chart nunca cria
`Secret`.

**Coordenação:** arquivos em PVC compartilhado (`/data/in`, `/data/out`,
`/data/.state`) + polling. Lease por diretório atômico (`os.mkdir`) com
heartbeat (TTL 60s) — um incidente nunca vira dois tickets; idempotência
persistida entre restarts; `settle` para arquivo ainda em escrita.

### Imagens e ambientes

| Origem | Imagem | Ambiente | Secret do CI |
|---|---|---|---|
| branch `dev` | `dev-<sha7>` | development | `KUBECONFIG_DEV` |
| branch `main` | `demo` | hml / demo | `KUBECONFIG_HML` |
| tag `v*` **estável** | `<versão>` + `production` | production | `KUBECONFIG_PROD` |

Imagens publicadas por esta tag:
`ghcr.io/iamcflb/incident-pipeline/agent-{redator,triador,especialista,handoff,ingest}`
nas tags `1.0.0`, `v1.0.0` e `production`.

`production` **só** anda em tag estável (`!contains(ref_name, '-')`). Um beta
publica a versão e não move o ponteiro de produção.

### Deploy: Helm é o único caminho (B-18)

`charts/incident-pipeline` — `version: 1.0.0`, `appVersion: "1.0.0"`.
O kustomize (`k8s/`) foi **removido**: dois caminhos divergiram em silêncio
(11 vars só no kustomize, 8 só no Helm). Agora:

```bash
helm -n agent-system upgrade --install incident-pipeline charts/incident-pipeline \
  -f charts/incident-pipeline/values-<env>.yaml
```

| Arquivo | Para quê |
|---|---|
| `values.yaml` | defaults seguros (hml/demo) |
| `values-dev.yaml` | este cluster (`localhost:32000`, tag `dev`, LLM on, ServiceMonitor/alerts com `release: obs`) |
| `values-prod.yaml` | produção (2 réplicas por agente, `storage 10Gi`, `usarLlm: true`) |

O chart renderiza 9 templates: Deployments dos 4 watchers, `ingest.yaml`,
`service.yaml`, `serviceaccount.yaml`, `pvc.yaml`, `networkpolicy.yaml`,
`servicemonitor.yaml`, `prometheusrule.yaml` (+ `_helpers.tpl`).

**Decisões estruturais do chart:**

- **Nunca cria `kind: Secret`** — credenciais entram por `existingSecret`
  (`agent-secrets`). `helm upgrade` não altera credencial; `SealedSecret`/Vault
  sobrevivem ao sync.
- **Pod Security Standards**: `runAsNonRoot`, `readOnlyRootFilesystem`,
  `allowPrivilegeEscalation: false`, `drop: [ALL]`, `seccompProfile: RuntimeDefault`.
- **`automountServiceAccountToken: false`**; RBAC least-privilege sem leitura de
  Secrets.
- **NetworkPolicy** default-deny; egress externo restrito a `especialista` e
  `handoff`.
- **Isolamento de volume**: só `agent-redator` (e opcionalmente `agent-ingest`)
  monta `subPath: in`; os outros só `out` e `.state`.
- **Sem `Secret` de valores vazios** — o chart *não* recria `agent-secrets`
  a cada upgrade (a falha do B-21 no kustomize).

### Configuração relevante (defaults desta versão)

| Value (Helm) | Default | Efeito |
|---|---|---|
| `existingSecret` | `agent-secrets` | Secret **fora** do chart |
| `settingsConfigMap` | `""` | se definido, modelo/endpoint vêm do ConfigMap `pipeline-settings` (troca sem `helm upgrade`) |
| `ingest.enabled` | `true` | a porta de entrada liga por padrão |
| `ingest.rateMax` / `rateWindow` | `120` / `60` | 429 por IP (0 desliga) |
| `agents.especialista.usarLlm` | `false` | em dev e prod: `true` |
| `agents.especialista.modeloLlm` | `""` | **sem default** — modelo vazio loga erro em vez de mentir |
| `agents.especialista.llmTimeoutSeconds` / `llmMaxRetries` | `60` / `1` | B-15: o default do SDK é 10 min com retry |
| `agents.handoff.canais` | `discord` | Google Chat/Slack/Teams/Jira/e-mail suportados |
| `agents.handoff.esperaAnaliseSegundos` | `600` | depois disso entrega marcando **AUSENTE** |
| `metrics.serviceMonitor.enabled` | `false` | em dev/prod: `true`, label `release: obs` |
| `metrics.alerts.enabled` | `false` | em dev/prod: `true` — 3 regras próprias |
| `retentionDays` | `"0"` | 0 = nunca poda |
| `lokiUrl` | `""` | em dev aponta para o Loki do cluster |

`scripts/incident_pipeline_cli.py`: `set-llm`, `set-webhook`, `doctor`,
`check-sources` — valida **antes** de gravar e grava no Secret que os
Deployments realmente referenciam.

### Observabilidade e auto-monitoramento (B-16, B-19)

`/metrics` em cada watcher (Prometheus exposition, stdlib) e `ServiceMonitor`
restringindo o selector aos **4 watchers** (o `agent-ingest` só tem `/health` —
era um target `down` permanente). Regras versionadas em
`templates/prometheusrule.yaml`:

| Alerta | Expressão | Para |
|---|---|---|
| `IncidentPipelineFalhas` | `increase(agent_pipeline_failures_total[15m]) > 0` | 10m |
| `IncidentPipelineRetryPreso` | `agent_pipeline_retry_pending > 0` | 15m |
| `IncidentPipelineSemScrape` | `up{job=~"agent-(redator\|triador\|especialista\|handoff)"} == 0` | 10m |

> **Nota (v1.0.1):** na v1.0.0 o `IncidentPipelineSemScrape` usava
> `up{job=~".*incident-pipeline.*"}`. O Prometheus nomeia o `job` pelo **nome do
> Service** (`agent-redator`, `agent-triador`…), então a expressão casava zero
> séries e o alerta nunca dispararia. Corrigido na v1.0.1, com teste de
> regressão em `tests/integration/test_helm_chart.py`.

Medido no cluster: 4/4 targets `up`; quebrar o webhook do Discord faz
`failures` subir e as regras entrarem em `pending`.

### Segurança desta versão

- Redação ampliada e extensível; escape HTML no Handoff; log JSON seguro.
- PSS, RBAC least-privilege sem leitura de Secrets, NetworkPolicy default-deny.
- **Trivy no CI (S-06)**: `scan-images` constrói cada imagem **sem publicar** e
  bloqueia CVE crítico/alto com correção disponível. Trivy 0.69.3 e gitleaks
  8.30.1 fixados por **checksum SHA-256** da release oficial.
- **CVE-2026-23949 / CVE-2026-24049** (setuptools/wheel vendorizados no
  `python:3.11-slim`): builder atualiza setuptools/wheel; o runtime não os leva.
- **`pip-audit`** no CI com setuptools do runner atualizado antes de auditar.
- **Token do ingest**: `scripts/ingest-token.sh status|rotate` confere/rotaciona
  nos 5 lugares (arquivo, 2 Secrets, config do Alertmanager, `.env`) com teste
  negativo (antigo → 401, novo → 202).
- **Política de dados para LLM externo** (B-14): `docs/politica-dados-llm.md`.

### CI/CD (`.github/workflows/ci-cd.yaml`)

push em `main`/`dev` e tag `v*` — jobs do `.github/workflows/ci-cd.yaml`:

| Job | O que faz |
|---|---|
| `test-shared`, `test-redator`, `test-triador`, `test-especialista`, `test-handoff` | pytest + `ruff` + `mypy` por pacote |
| `test-integration` | `ruff` em `tests/integration` + `scripts`; `pytest tests/integration` com **Helm instalado** (os testes fazem `helm lint` e `helm template`); `make e2e` (`verify_watchers_e2e.py`) |
| `security-scanning` | gitleaks 8.30.1 e `pip-audit` (binário/CLI) |
| `scan-images` | Trivy 0.69.3 em cada imagem, **sem publicar**; bloqueia CVE alto/crítico com correção |
| `build-images` | buildx + push (matriz por agente) |
| `deploy-dev` / `deploy-hml` / `deploy-prod` | `helm upgrade --install` + `rollout status`; jobs estáticos por ambiente (sem kubeconfig: `skipped` com aviso, nunca finge implantar) |

`pages.yml` publica `docs/index.html` (landing autocontida, sem CDN) — falha
com 403 até ativar GitHub Pages em Settings → Pages → Source: GitHub Actions.

### Documentação

| Documento | Conteúdo |
|---|---|
| [CHANGELOG.md](../CHANGELOG.md) | o que mudou em cada versão, com limitações declaradas |
| [docs/visao.md](visao.md) | o que é, para quem é e para quem não é; critério de pronto |
| [docs/guia-de-uso.md](guia-de-uso.md) | enviar log, acompanhar, ler artefatos, configurar canal |
| [docs/backlog.md](backlog.md) | pendências abertas por prioridade |
| [docs/politica-dados-llm.md](politica-dados-llm.md) | o que pode sair para LLM externo |
| [docs/adr/README.md](adr/README.md) | índice de ADRs com status real |
| [charts/incident-pipeline/README.md](../charts/incident-pipeline/README.md) | uso do chart (values, Argo CD multi-source) |
| [ops/COMO-RETOMAR.md](../ops/COMO-RETOMAR.md) | retomar o ambiente depois de desligar |
| [docs/operacao/](operacao/) | ambiente local (compose), CLI, e2e no microk8s, landing page |

---

## Verificação desta versão

| Check | Resultado |
|---|---|
| `make test-fast` (shared + 4 agentes + integração) | **372 passed**, 0 falhas (~26s) |
| `make lint` (ruff por pacote) | 6× `All checks passed` |
| `make typecheck` (mypy por pacote) | 5× `Success` |
| `helm lint charts/incident-pipeline` | 0 failed |
| `helm template` em `values-dev`, `values` e `values-prod` | ok; `agent-ingest` presente nos 3 |
| CI último run (`main`) | verde (`test-*`, lint, mypy, helm, e2e, scan-images, pip-audit, gitleaks) |
| Cluster de dev (microk8s, `agent-system`) | 5 pods `Running`; `ServiceMonitor` 4/4 `up` |
| `make e2e` | entrega real no webhook; segredo não sai no payload |

---

## Limitações conhecidas (declaradas, não descobertas depois)

Assumidas para não serem surpresa em produção — a lista de trabalho está em
[docs/backlog.md](backlog.md):

- **Cobertura 58–74% nos agentes** (B-12, P1): shared 87%, redator 72%,
  triador 58%, especialista 69%, handoff 74%. Meta era 80%. Não impede instalar
  nem alimentar — o `make test` e o CI estão verdes.
- **Análise sem logs do pod** (B-13): o LLM vê o alerta, não o log do pod.
- **Configuração espalhada** (B-17): envs + Secret + values; sem `pipeline-config`
  único.
- **`doctor` fora do cluster** (B-20): não há Job/CronJob de preflight.
- **Segurança plano B-30..B-34 aberto**: PII/entropia, guardrails de saída,
  SSRF, regras `S`, HMAC no webhook.
- **Sem HPA/KEDA** (ADR 005): réplicas estáticas em `values-prod.yaml`.
- **PVC `ReadWriteOnce`**: todos os agentes no mesmo nó; S3/Kafka são Fase 2.
- **Credenciais vazias de fábrica**: sem webhook/LLM configurado, o handoff
  retenta em backoff (de propósito). Configure com o CLI.
- **Landing no Pages**: falha com 403 até a ativação manual em Settings.

---

## Upgrade de `v1.0.0-beta.1` para `v1.0.0`

1. **Deploy passa a ser só Helm.** O `k8s/` (kustomize) não existe mais.
   Quem implantava por `kubectl apply -k` precisa migrar para
   `helm upgrade --install ... -f charts/incident-pipeline/values-<env>.yaml`.
   Recursos criados por kustomize têm `managed-by: kustomize` — o Helm recusa
   adotá-los sem as labels/anotações de release (adoção manual, recurso a
   recurso; passos no B-18 de `docs/backlog.md`).
2. **A tag da imagem mudou de `1.0.0-beta.1` para `1.0.0`** em `values.yaml` e
   `values-prod.yaml`. Em dev, `values-dev.yaml` usa `localhost:32000:dev`.
3. **O Secret não é mais gerado por `apply`.** Continua `existingSecret`
   (`agent-secrets`); `helm upgrade` não toca nele.
4. **`LLM_TIMEOUT_SECONDS`/`LLM_MAX_RETRIES`** (defaults 60s/1) entram nos
   Deployments; os nomes antigos em português (`LLM_TIMEOUT_SEGUNDOS`/
   `LLM_MAX_TENTATIVAS`) ainda são aceitos.
5. **`CANAIS` default passou a `discord`** (era `google_chat` em alguns
   caminhos). Ajuste `agents.handoff.canais` se o seu canal é outro.

Depois do upgrade, a verificação de sempre:

```bash
helm -n agent-system status incident-pipeline
kubectl -n agent-system rollout status deployment/agent-redator --timeout=180s
kubectl -n agent-system get pods
python3 scripts/incident_pipeline_cli.py doctor
```

---

## O que fica para depois (Fase 2, decisões já tomadas)

- **S3 + Kafka** (multi-réplica por agente, retenção longa) — só quando o PVC
  `ReadWriteOnce` ou a retenção doerem de verdade; ADR 002/003.
- **HPA/KEDA** — ADR 005, proposta.
- **Streaming no Redator** para logs > 50 MB.
- **Temporal.io, API Gateway, ChatOps** — descartados (ver README).
