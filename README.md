# Incident Pipeline

[![CI](https://github.com/iamcflb/incident-pipeline/actions/workflows/ci-cd.yaml/badge.svg)](https://github.com/iamcflb/incident-pipeline/actions/workflows/ci-cd.yaml)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Kubernetes](https://img.shields.io/badge/k8s-1.28+-blue.svg)](https://kubernetes.io/)

> **Pipeline de processamento de incidentes técnicos** — Ingest → Sanitização → Classificação → Análise de Causa Raiz → Handoff (Jira/Slack/Email)

**Site:** <https://iamcflb.github.io/incident-pipeline/> · **Documentação:** [O que é o projeto](docs/visao.md) · [Guia de uso](docs/guia-de-uso.md) · [ADRs](docs/adr/README.md) · [Backlog](docs/backlog.md) · [Ambiente local](docs/operacao/ambiente-local-docker-compose.md) · [Contribuir](CONTRIBUTING.md) · [Segurança](SECURITY.md) · [Retomar ambiente](ops/COMO-RETOMAR.md)

---

## 🎯 Visão Geral

Sistema de micro-agentes independentes para processamento automatizado de logs/erros técnicos:

```
┌─────────────┐    ┌─────────────┐    ┌─────────────┐    ┌─────────────┐    ┌─────────────┐
│   BRUTO     │───▶│  REDATOR    │───▶│  TRIADOR    │───▶│ESPECIALISTA │───▶│  HANDOFF    │
│  (logs/     │    │ (sanitiza   │    │ (classifica │    │ (causa raiz │    │ (Jira/Slack/│
│  erros)     │    │  senhas/    │    │  domínio,   │    │  + solução) │    │  Email)     │
│             │    │  tokens)    │    │  severidade)│    │             │    │             │
└─────────────┘    └─────────────┘    └─────────────┘    └─────────────┘    └─────────────┘
```

### Fluxo de Dados

| Etapa | Agente | Input | Output | Responsabilidade |
|-------|--------|-------|--------|------------------|
| 0 | **Ingest** | `POST /ingest`, `POST /alerts/alertmanager` (`:8081`) | `bruto_*.txt` em `/data/in` | Porta de entrada HTTP (Bearer + rate limit 120 req/60s por IP fora de local). Grava atômico para o Redator |
| 1 | **Redator** | `bruto*.txt` | `*_limpo.txt` + `.record.json` | Remove segredos (senhas, tokens, JWT, chaves AWS, URLs DB) |
| 2 | **Triador** | `*_limpo.txt` | `*_limpo.classificacao.json` | Classifica domínio (Airflow, K8s, Hadoop, Spark, Kafka, DB, Network, Security), severidade, ambiguidade |
| 3 | **Especialista** | `*_limpo.classificacao.json` (se ambíguo) | `*_limpo.classificacao.analise.json` | Causa raiz, solução sugerida, ações imediatas/preventivas, referências (runbooks) |
| 4 | **Handoff** | `*_limpo.classificacao.json` + análise | `*_limpo.classificacao.handoff.json` | Cria issue Jira, posta no Slack, envia Email/Teams |

> A etapa 0 é opcional: escrever um `bruto_*.txt` direto em `/data/in` (ou no
> PVC) continua funcionando. Ela existe para que o pipeline seja alimentável
> sem `kubectl exec`.

---

## 🏗️ Arquitetura

### Micro-agentes (Deploy Independente)

| Agente | Linguagem | Port | Recursos (dev) | Recursos (prod) | Escala |
|--------|-----------|------|----------------|-----------------|--------|
| **Redator** | Python 3.11 | 8080 | 50m CPU / 64Mi RAM | 200m CPU / 256Mi RAM | Réplicas estáticas (HPA no roadmap) |
| **Triador** | Python 3.11 | 8080 | 50m CPU / 128Mi RAM | 200m CPU / 512Mi RAM | Réplicas estáticas (KEDA no roadmap) |
| **Especialista** | Python 3.11 | 8080 | 100m CPU / 256Mi RAM | 500m CPU / 1Gi RAM | Réplicas estáticas |
| **Handoff** | Python 3.11 | 8080 | 50m CPU / 128Mi RAM | 200m CPU / 512Mi RAM | Réplicas estáticas |
| **Ingest** | Python 3.11 | 8081 | 50m CPU / 64Mi RAM | 50m CPU / 64Mi RAM | Réplicas estáticas |

> HPA/KEDA (ADR 005) **não estão implementados**: o overlay `prod` usa réplicas
> estáticas. A coluna acima reflete o manifest, não a intenção.

### Comunicação

- **Fase 1 (atual, dev e produção de baixa escala)**: Arquivos em PVC compartilhado (`/data/in`, `/data/out`) + polling watchers
- **Fase 2 (quando houver demanda concreta)**: S3 (objetos) + Kafka (eventos de coordenação)
- **Contrato**: Schemas Pydantic em `shared/src/agent_shared/schemas.py` (single source of truth)

### Por que a Fase 1 basta hoje

S3 e Kafka são roadmap, não pré-requisito. O que a Fase 1 já resolve:

- **Idempotência persistente**: cada watcher guarda em `/data/.state/*.json` o que já processou
  (nome + hash do conteúdo), com escrita atômica. Reiniciar o pod **não** reprocessa a fila —
  o `set()` em memória do código original reprocessava tudo.
- **Ordem garantida**: o handoff de um incidente ambíguo só dispara quando a análise do
  especialista existe no disco, então o ticket nunca sai sem causa raiz.
- **Retry com backoff**: um arquivo que derruba o agente é retentado com espera crescente
  (até 60s), em vez de a cada 2s para sempre.
- **Health real**: cada watcher sobe `/health` (stdlib, sem dependência nova), usado pelas
  probes de liveness/readiness do k8s e pelo `HEALTHCHECK` da imagem.

O que a Fase 1 **não** faz, e por isso S3/Kafka continuam no roadmap:

| Limitação | Quando dói | Solução |
|-----------|-----------|---------|
| PVC `ReadWriteOnce` (`charts/incident-pipeline/templates/pvc.yaml`) | montar o mesmo volume em pods de agentes em nodes diferentes | RWX (NFS/CEPH) ou S3 |
| Estado por agente, não compartilhado | duas réplicas do mesmo agente | fila (Kafka) com consumer group |
| Artefatos morrem com o cluster (`local-path`) | retenção/auditoria de longo prazo | S3 com lifecycle (ADR 003) |

Nenhum desses três é bloqueio para o uso atual (um agente por etapa, cluster único).

### Storage

| Dado | Storage | Retenção |
|------|---------|----------|
| Arquivos brutos/processados | S3 (MinIO/CEPH/AWS) | 30d hot → 1y cold → delete |
| Logs estruturados | Loki | 90d |
| Metadados pipeline | PostgreSQL | 5y |

### Segurança

- **RBAC por agente**: ServiceAccount + Role + RoleBinding por agente
- **Secrets**: SealedSecrets (dev) / Vault CSI (prod)
- **Network Policies**: Isolamento entre agentes
- **Pod Security Standards**: non-root, read-only FS, drop ALL capabilities

---

## 🚀 Quick Start

### Pré-requisitos

Só para rodar o pipeline local: **Docker + Docker Compose**.
Para o cluster: kubectl + Helm (o chart em `charts/incident-pipeline/` é o caminho único).

### Desenvolvimento Local (recomendado)

Um caminho, sem cluster e sem credencial. Funciona em máquina limpa.

```bash
git clone git@github.com:iamcflb/incident-pipeline.git
cd incident-pipeline

make up      # pipeline completo: ingest + redator + triador + especialista + handoff
make demo    # sobe + envia um incidente + colhe a entrega local
```

Em ~10s os artefatos aparecem em `data/out/` e a entrega em
`data/out/entregas/`:

```bash
make entregas          # o que o sink recebeu
make ultima-entrega    # última entrega legível
make logs              # logs de todos os serviços
```

O default entrega num **sink local** (porta 8099), então funciona sem webhook.
Para entregar no Google Chat ou Discord de verdade, basta preencher a URL no
`.env` — ver [ambiente-local-docker-compose.md](docs/operacao/ambiente-local-docker-compose.md).

Testes e qualidade:

```bash
make test-fast     # 372 testes, ~30s
make lint && make typecheck
make e2e           # pipeline real: ingest HTTP -> 4 watchers -> entrega
```

Observabilidade (opcional): `make up-obs` sobe Prometheus e Grafana, com
dashboard pronto em <http://127.0.0.1:3000>.

### Branches, imagens e ambientes

O **nome da imagem** diz o ambiente (a branch pode ter outro nome):

| Origem | Imagem publicada | Ambiente | Values (Helm) | Secret |
|---|---|---|---|---|
| branch `main` | `demo` | hml / demo | `charts/incident-pipeline/values.yaml` | `KUBECONFIG_HML` |
| branch `dev` | `dev-<sha7>` | development | `charts/incident-pipeline/values-dev.yaml` | `KUBECONFIG_DEV` |
| tag `v*` estável | `<versão>` + `production` | production | `charts/incident-pipeline/values-prod.yaml` | `KUBECONFIG_PROD` |

Se você tem uma imagem, sabe de onde ela veio: `demo` é o que está na `main`,
`dev-5e947f8` é o commit `5e947f8` na `dev`, `production` é um release já
promovido.

- `production` só é publicada em **tag estável** (`v1.0.0`). Um pré-release
  como `v1.1.0-rc.1` publica `v1.1.0-rc.1` e `1.1.0-rc.1`, mas **não** move
  produção.
- `dev-<sha7>` torna o commit rastreável: `dev-5e947f8`.
- `values-dev.yaml` usa `imagePullPolicy: Always` porque `dev` é tag mutável; em `hml`/`prod` o cache é desejado.

Os kubeconfigs são opcionais: sem o secret, o job de deploy é **pulado com
aviso** (as imagens continuam sendo publicadas). Para implantar de verdade em
CI, adicione `KUBECONFIG_DEV`/`KUBECONFIG_HML`/`KUBECONFIG_PROD` nos secrets do
repositório.

### Deploy no Kubernetes (microk8s)

O cluster é **microk8s**, não mais k3d. O `kubectl` do sistema pode apontar
para um contexto antigo — use `microk8s kubectl`, ou alinhe o contexto:

```bash
microk8s config > ~/.kube/config     # assume o microk8s como contexto atual
microk8s kubectl get nodes           # nó único, StorageClass local-path
```

**Imagens.** O CI publica em `ghcr.io/iamcflb/incident-pipeline/agent-*` com tag
`main`. O pacote é **privado**: o cluster não puxa sem credencial. Duas saídas:

```bash
# A) imagePullSecret no namespace (uma vez)
kubectl create namespace agent-system --dry-run=client -o yaml | kubectl apply -f -
kubectl -n agent-system create secret docker-registry ghcr-creds \
  --docker-server=ghcr.io \
  --docker-username=<seu-usuario> \
  --docker-password=<PAT com read:packages>
kubectl -n agent-system patch serviceaccount default \
  -p '{"imagePullSecrets":[{"name":"ghcr-creds"}]}'

# B) build local e publique no registry interno
#    O registro em uso é o addon `registry` do microk8s, em localhost:32000
#    (NodePort). O 5000 é o default histórico e NÃO existe neste cluster.
make docker-build REGISTRY=localhost:32000 TAG=dev
make docker-push   REGISTRY=localhost:32000 TAG=dev
kubectl -n agent-system rollout restart deploy
```

> `make docker-build` constrói com contexto na raiz do repo (os Dockerfiles
> fazem `COPY shared ./shared/`). Antes ele usava `./agents/<x>` e falhava em
> `COPY shared: not found` — o mesmo erro que o CI já tinha corrigido.

Deploy e teste:

```bash
make deploy-dev

# Porta de entrada HTTP (agent-ingest, 8081) — precisa do Ingest rodando
kubectl -n agent-system port-forward svc/agent-ingest 8081:8081 &
# Se `ingest-auth-token` estiver preenchido no Secret, adicione:
#   -H "Authorization: Bearer $TOKEN"
curl -s -X POST http://127.0.0.1:8081/ingest \
  -H 'Content-Type: text/plain' \
  --data-binary $'ERROR - senha=teste123 token=abc456\nDAG etl task load failed\n'

# Alternativa (sem Service): escrever direto no PVC
kubectl exec -n agent-system deploy/agent-redator -c redator -- bash -c '
  echo "ERROR - senha=teste123 token=abc456
  DAG exemplo_dag task task1 failed
  Scheduler heartbeat missed" > /data/in/bruto_teste.txt
'
sleep 15
kubectl exec -n agent-system deploy/agent-redator -c redator -- ls -la /data/out /data/.state
```

`-c redator` funciona, mas o container tem o nome do agente no manifesto;
`kubectl exec` sem `-c` só escolhe automaticamente quando há um único container.

### Usar de verdade

O README cobre instalação e deploy. Para o **uso no dia a dia** — enviar um log,
acompanhar, ler os artefatos JSON, configurar o canal, reprocessar e
troubleshooting — veja **[docs/guia-de-uso.md](docs/guia-de-uso.md)**.

Resumo do caminho mais curto:

```bash
make demo            # pipeline completo, entrega local, sem cluster e sem credencial

# ou, no cluster:
kubectl -n agent-system exec deploy/agent-redator -c redator -- \
  bash -c 'cat > /data/in/bruto_001.txt' <<< "ERROR - senha=x DAG failed"
kubectl -n agent-system exec deploy/agent-redator -c redator -- ls -la /data/out
```

## 📦 Estrutura do Projeto

```
incident-pipeline/
├── agents/
│   ├── redator/           # Sanitização de segredos + receiver HTTP/Alertmanager
│   │   ├── src/redator/
│   │   │   ├── main.py
│   │   │   └── ingest.py  # POST /ingest e /alerts/alertmanager (stdlib)
│   │   ├── tests/
│   │   ├── watcher.py     # Loop de polling compartilhado + idempotência + /health + /metrics
│   │   ├── Dockerfile     # Multi-stage, non-root, sem gcc
│   │   └── pyproject.toml
│   ├── triador/           # Classificação de domínio (calibrada + keywords extras)
│   │   ├── src/triador/
│   │   ├── tests/
│   │   ├── watcher.py
│   │   ├── Dockerfile
│   │   └── pyproject.toml
│   ├── especialista/      # Análise causa raiz (KB plugável / LLM OpenAI-compatible/Anthropic)
│   │   ├── src/especialista/
│   │   ├── tests/
│   │   ├── watcher.py
│   │   ├── Dockerfile
│   │   └── pyproject.toml
│   └── handoff/           # Notificação Jira/Slack/Email/Teams/Google Chat
│       ├── src/handoff/
│       │   ├── main.py
│       │   └── http_client.py  # HTTP_IP_FAMILY=4|6|auto
│       ├── tests/
│       ├── watcher.py
│       ├── Dockerfile
│       └── pyproject.toml
├── shared/                # Biblioteca comum
│   ├── src/agent_shared/
│   │   ├── schemas.py     # Pydantic models (UTC aware, alias ambiguo/ambíguo)
│   │   ├── utils.py       # Redaction extensível, logging JSON seguro, pipeline ID
│   │   ├── state.py       # Idempotência persistente dos watchers
│   │   ├── leases.py      # Lease atômico por arquivo entre réplicas
│   │   ├── retention.py   # Poda opcional do PVC por RETENTION_DAYS
│   │   ├── health.py      # Endpoints /health e /metrics (Prometheus 0.0.4, stdlib)
│   │   └── watcher.py     # Loop de polling, settle, backoff e ordenação
│   ├── tests/
│   └── pyproject.toml
├── charts/
│   └── incident-pipeline/ # Helm chart GitOps-ready (existingSecret, PSS, NetworkPolicy, ServiceMonitor)
├── charts/
│   └── incident-pipeline/ # único caminho de deploy (Helm): templates + values{-dev,-prod}.yaml
├── docs/adr/              # Architecture Decision Records
│   ├── 001-microservicos-agentes-independentes.md
│   ├── 002-comunicacao-arquivos-s3-kafka.md
│   ├── 003-armazenamento-s3-loki-postgres.md
│   ├── 004-seguranca-rbac-secrets.md
│   └── 005-escalabilidade-hpa-keda.md
├── monitoring/
│   ├── prometheus.yml
│   └── grafana/
│       ├── datasources/
│       └── dashboards/
├── scripts/
│   └── verify_watchers_e2e.py  # Integração: 4 watchers em paralelo (make e2e)
├── docker-compose.yml     # Stack local completa
├── Makefile               # Comandos unificados
└── .github/workflows/ci-cd.yaml
```

### Deploy com Helm (`charts/incident-pipeline`)

**O chart é o único caminho de deploy** (o kustomize foi removido no B-18: os dois caminhos divergiam em silêncio). Instale com:

```bash
helm -n agent-system upgrade --install incident-pipeline charts/incident-pipeline \
  -f charts/incident-pipeline/values-dev.yaml
```

Detalhes e values em [`charts/incident-pipeline/`](charts/incident-pipeline/README.md):

- Usa **`existingSecret`** (nunca gera `kind: Secret` vazio, evitando sobrescrever SealedSecrets/Vault no sync).
- Aplica Pod Security Standards (`readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `drop: [ALL]`, `RuntimeDefault`), `automountServiceAccountToken: false` e `NetworkPolicy` default-deny.
- Isola `subPath: in` exclusivamente em `agent-redator` (e opcionalmente `agent-ingest`).
- Suporta `ServiceMonitor` opcional (`metrics.serviceMonitor.enabled: true`) e ConfigMaps plugáveis para padrões de redação, palavras-chave do Triador e base de conhecimento do Especialista.

---

### Documentação operacional

- [Guia de uso](docs/guia-de-uso.md): como enviar logs, ler os artefatos e entregar.
- [incident-pipeline-cli](docs/operacao/incident-pipeline-cli.md): configura LLM e webhooks no Secret, com teste antes de gravar, e valida as fontes (`doctor`, `check-sources`).
- [Teste ponta a ponta no microk8s local](docs/operacao/teste-e2e-microk8s-local.md): topologia, passos com alertas reais, verificação e tabela de problemas conhecidos.
- [Backlog](docs/backlog.md): pendências abertas e entregas por ciclo.
- [Ciclos](docs/ciclos.md): a ordem dos próximos ciclos (segurança → contexto → dívida técnica), com critério de pronto.

## ⚙️ Configuração

### Variáveis de Ambiente (por agente)

| Variável | Redator | Triador | Especialista | Handoff |
|----------|---------|---------|--------------|---------|
| `LOG_LEVEL` | ✅ | ✅ | ✅ | ✅ |
| `INPUT_PATH` | ✅ | ✅ | ✅ | ✅ |
| `OUTPUT_PATH` | ✅ | ✅ | ✅ | ✅ |
| `STATE_PATH` | ✅ | ✅ | ✅ | ✅ |
| `HEALTH_PORT` | ✅ | ✅ | ✅ | ✅ |
| `RETENTION_DAYS` | ✅ | ✅ | ✅ | ✅ |
| `PADROES_CUSTOMIZADOS_PATH` / `PADROES_CUSTOMIZADOS` | ✅ | | | |
| `INGEST_PORT` / `INGEST_AUTH_TOKEN` / `INGEST_MAX_BYTES` | ✅ (ingest) | | | |
| `INGEST_RATE_MAX` / `INGEST_RATE_WINDOW` | ✅ (ingest) | | | |
| `MODELO_CLASSIFICACAO` | | ✅ | | |
| `THRESHOLD_CONFIANCA` | | ✅ | | |
| `PALAVRAS_CHAVE_PATH` | | ✅ | | |
| `USAR_LLM` | | | ✅ | |
| `MODELO_LLM` | | | ✅ | |
| `LLM_BASE_URL` (Ollama / vLLM / LiteLLM) | | | ✅ | |
| `BASE_CONHECIMENTO_PATH` (arquivo ou diretório JSON) | | | ✅ | |
| `CANAIS` | | | | ✅ |
| `HTTP_IP_FAMILY` (`auto` / `4` / `6`) | | | | ✅ |
| `JIRA_PROJECT_KEY` | | | | ✅ |
| `SLACK_WEBHOOK_URL` (secret) | | | | ✅ |
| `GOOGLE_CHAT_WEBHOOK_URL` (secret) | | | | ✅ |
| `TEAMS_WEBHOOK_URL` (secret) | | | | ✅ |

`STATE_PATH` (default `/data/.state`) guarda o JSON de idempotência de cada watcher —
precisa estar no PVC, não no filesystem do container, senão o restart reprocessa tudo.

### Health e probes

Cada watcher sobe `GET /health` em `HEALTH_PORT` (default 8080):

```bash
curl -s localhost:8080/health | jq
{
  "status": "ok",
  "agent": "triador",
  "uptime_seconds": 412.3,
  "processados_nesta_sessao": 7,
  "falhas_nesta_sessao": 0,
  "arquivos_conhecidos": 184,
  "ultimo_processamento": "2026-12-10T11:28:31",
  "em_espera_de_retry": 0
}
```

É o mesmo endpoint usado pelo `HEALTHCHECK` da imagem e pelas `livenessProbe`/
`readinessProbe` dos quatro Deployments (`charts/incident-pipeline/templates/deployments.yaml`). Sem ele um pod
ficaria `unhealthy` eternamente, porque os agentes não expõem outra API.

### Canal Google Chat (webhook de entrada)

`google_chat` usa o [webhook de entrada do Google Chat](https://developers.google.com/workspace/chat/quickstart/webhooks):
um `POST` em `https://chat.googleapis.com/v1/spaces/<space>/messages?key=...&token=...`
com `{"cardsV2": [...]}`, respondendo 200. Não precisa de SDK nem de service
account — usa `requests`, que já é dependência do handoff (diferente do Slack,
que exigia o extra `slack`) — e é o canal mais simples de testar numa empresa
sem Slack.

```bash
# 1. Na sala do Google Chat: Apps e integrações -> Webhooks -> Criar
# 2. Use a URL gerada:
export GOOGLE_CHAT_WEBHOOK_URL='https://chat.googleapis.com/v1/spaces/AAA/messages?key=K&token=T'

# 3. Teste ponta a ponta no ambiente local
#    (preencha GOOGLE_CHAT_WEBHOOK_URL no .env e rode `make demo`)
make demo
#   ou, direto num arquivo já classificado:
python3 -m handoff /tmp/limpo.classificacao.json --canais google_chat

# Discord: mesma ideia, com DISCORD_WEBHOOK_URL no .env
#   (Server Settings -> Integrations -> Webhooks)
```

No k8s o valor vem do secret `agent-secrets` (`existingSecret` do chart), chave
`google-chat-webhook-url` — preencha com `incident-pipeline-cli set-webhook` ou
SealedSecret. O chart NUNCA cria o Secret; `helm upgrade` não altera credenciais.
Enquanto o webhook não estiver configurado o canal retorna `skipped`, e como
nenhum canal entregou o handoff levanta `HandoffNaoEntregue` — o incidente
**não** é marcado como processado e é retentado (ver B-01 no backlog).

O webhook do Chat limita a mensagem a 32.000 bytes; a descrição é cortada em
6.000 caracteres e o payload completo continua em `*.handoff.json`.

### Secrets (k8s)

O Secret entra por `existingSecret` (default `agent-secrets`) — o chart não cria
nem reescreve `kind: Secret`. Crie/popule uma vez por Usuário:

```yaml
# Criado FORA do chart (SealedSecret, Vault, ou o CLI do projeto):
apiVersion: v1
kind: Secret
metadata:
  name: agent-secrets
  namespace: agent-system
stringData:
  slack-webhook-url: ""
  jira-url: ""
  jira-user: ""
  jira-token: ""
  smtp-host: ""
  smtp-port: "587"
  smtp-user: ""
  smtp-pass: ""
  email-from: ""
  email-to: ""
  teams-webhook-url: ""
  openai-api-key: ""
  anthropic-api-key: ""
```

---

## 📊 Observabilidade

### O que existe hoje: `/health`

Cada watcher expõe um endpoint real, usado pelas probes do k8s:

```bash
kubectl -n agent-system port-forward deploy/agent-handoff 8080:8080 &
curl -s localhost:8080/health
```

```json
{
  "status": "ok",
  "agent": "handoff",
  "uptime_seconds": 412.3,
  "processados_nesta_sessao": 7,
  "falhas_nesta_sessao": 0,
  "arquivos_conhecidos": 184,
  "ultimo_processamento": "2026-12-11T01:10:43",
  "em_espera_de_retry": 0
}
```

### Métricas Prometheus (`/metrics`)

Cada watcher expõe `GET /metrics` no formato Prometheus exposition 0.0.4 (stdlib, na mesma porta `HEALTH_PORT` do `/health`), lendo diretamente `Varredura.stats()`:

```bash
kubectl -n agent-system port-forward deploy/agent-handoff 8080:8080 &
curl -s localhost:8080/metrics
```

| Métrica | Tipo | Origem |
|---------|------|--------|
| `agent_pipeline_processed_total{agent}` | `counter` | `processados_nesta_sessao` |
| `agent_pipeline_failures_total{agent}` | `counter` | `falhas_nesta_sessao` |
| `agent_pipeline_retry_pending{agent}` | `gauge` | `em_espera_de_retry` |
| `agent_pipeline_known_files{agent}` | `gauge` | `arquivos_conhecidos` |
| `agent_pipeline_uptime_seconds{agent}` | `gauge` | `uptime_seconds` |

No Helm chart, `metrics.serviceMonitor.enabled: true` liga a coleta automática via `kube-prometheus-stack` (já ligado em `values-prod.yaml`; em dev, `values-dev.yaml`).

### Logs

Os agentes logam JSON em stdout (uma linha por evento), o que é coletável por
qualquer stack que leia stdout de container:

```json
{"timestamp": "2026-12-11 01:10:42", "level": "INFO", "agent": "triador", "message": "Classificação: airflow (confiança: 0.39, severidade: high, ambíguo: True)"}
```

```bash
# Todos os erros do namespace
kubectl -n agent-system logs -l app=agent-redator -c redator | grep '"level": "ERROR"'

# Seguindo uma execução
kubectl -n agent-system logs deploy/agent-handoff -c handoff -f
```

### Dashboards (Grafana)

`monitoring/grafana/` tem provisioning e um dashboard de exemplo pronto para ser
adaptado às métricas expostas em `/metrics` (`agent_pipeline_*`).

## 🧪 Testes

```bash
# Todos os testes
make test

# Por agente
make test-shared
make test-redator
make test-triador
make test-especialista
make test-handoff

# Cobertura
make test && coverage report

# CI local completo
make ci  # lint + typecheck + test
```

### Cobertura Atual

Medido com `make test-fast` + `--cov` (96 testes):

| Pacote | Coverage |
|--------|----------|
| `agent_shared` (schemas/utils/state/health/watcher) | 95% |
| `redator` | 48% |
| `triador` | 53% |
| `especialista` | 54% |
| `handoff` | 56% |
| **Total** | **68%** |

Os 100% de `schemas.py` e `health.py` cobrem justamente o contrato entre agentes e o endpoint
que as probes do k8s usam. A cobertura baixa dos agentes é concentrada nos caminhos CLI
(`main()` / `argparse`), não na lógica de processamento.

### Verificação de integração

```bash
make e2e    # sobe os 4 watchers em processos separados e valida ordem + idempotência
```

O script `scripts/verify_watchers_e2e.py` grava um `bruto*.txt`, espera as quatro etapas,
e falha se o handoff sair sem causa raiz (ordem quebrada) ou se algum arquivo for
reprocessado numa varredura seguinte.

---

## 🔧 CI/CD

### Pipeline (`.github/workflows/ci-cd.yaml`)

```mermaid
graph LR
    A[Push] --> B[Test Shared]
    A --> C[Test Redator]
    A --> D[Test Triador]
    A --> E[Test Especialista]
    A --> F[Test Handoff]
    B & C & D & E & F --> G[Build Images]
    G --> H[Deploy Dev]
    H --> I[Tag Release]
    I --> J[Deploy Prod]
```

### Triggers

| Evento | Ação |
|--------|------|
| `push` to `main`/`develop` | Test → Build → Deploy Dev |
| `push` tag `v*` | Test → Build → Deploy Prod |
| `pull_request` | Test only |

### Secrets Necessários (GitHub)

| Secret | Descrição |
|--------|-----------|
| `KUBECONFIG_DEV` | kubeconfig cluster dev |
| `KUBECONFIG_PROD` | kubeconfig cluster prod |
| `GHCR_TOKEN` | Token para ghcr.io (auto: `GITHUB_TOKEN`) |

---

## 📋 ADRs (Decisões de Arquitetura)

| ADR | Título | Status |
|-----|--------|--------|
| [001](docs/adr/001-microservicos-agentes-independentes.md) | Micro-agentes como serviços independentes | ✅ Aceito |
| [002](docs/adr/002-comunicacao-arquivos-s3-kafka.md) | Comunicação via Arquivos + S3 (eventual Kafka) | ✅ Aceito |
| [003](docs/adr/003-armazenamento-s3-loki-postgres.md) | Storage: S3 + Loki + PostgreSQL | ✅ Aceito |
| [004](docs/adr/004-seguranca-rbac-secrets.md) | RBAC por agente + SealedSecrets/Vault | ✅ Aceito |
| [005](docs/adr/005-escalabilidade-hpa-keda.md) | HPA + KEDA + PriorityClass | ✅ Aceito |

---

## 🐛 Troubleshooting

### Pods em CrashLoopBackOff

```bash
# Ver logs
kubectl logs -n agent-system -l app=agent-redator --tail=100

# Ver eventos
kubectl describe pod -n agent-system -l app=agent-redator

# Verificar recursos
kubectl top pods -n agent-system
```

### Watcher não processa arquivos

```bash
# Verificar se arquivo existe no PVC
kubectl exec -n agent-system deploy/agent-redator -- ls -la /data/in

# Testar glob manualmente
kubectl exec -n agent-system deploy/agent-redator -- python -c "
from pathlib import Path
print(list(Path('/data/in').glob('bruto*.txt')))
"
```

### Imagem não encontrada (ErrImagePull)

No microk8s não existe `k3d image import`: o cluster puxa de um registry.
Causa mais comum é o pacote do GHCR ser privado (401) — ver "Deploy no
Kubernetes (microk8s)". Confira o evento antes de supor:

```bash
kubectl -n agent-system describe pod -l app=agent-redator | grep -A3 Events
kubectl -n agent-system get events --sort-by=.lastTimestamp | tail -10
```

### Health check falha (404 /health)

```bash
# O health/metrics é servido por agent_shared.health (stdlib, sem FastAPI).
# Teste as rotas direto dentro do pod:
kubectl exec -n agent-system deploy/agent-redator -c redator -- python -c "
import urllib.request
for rota in ('/health', '/metrics'):
    r = urllib.request.urlopen('http://127.0.0.1:8080' + rota, timeout=3)
    print(rota, r.status, r.headers.get('Content-Type'))
"
```

---

## 📈 Roadmap

Estado real em 2026-12-20: **v1.0.1** (tag `v1.0.1`; a `v1.0.0` é a mesma coisa
sem o fix do alerta de scrape). 372 testes, CI verde
(`pytest`, `ruff`, `mypy`, `helm lint`, `e2e`, imagens e tag de release).
Detalhe priorizado em [docs/backlog.md](docs/backlog.md); o escopo da versão em
[CHANGELOG.md](CHANGELOG.md) e [docs/release-v1.0.0.md](docs/release-v1.0.0.md).

### Feito (v0.1.0 → v1.0.0)

- [x] 4 micro-agentes com deploy independente (ADR 001)
- [x] **Porta de entrada HTTP** — `agent-ingest` com `POST /ingest` e `/alerts/alertmanager` (chart Helm, caminho único desde o B-18)
- [x] Coordenação por arquivos em PVC + polling (ADR 002, Fase 1)
- [x] Idempotência persistente entre restarts
- [x] **Lease entre réplicas** — sem ticket duplicado (B-01)
- [x] **Settle** — não processa arquivo ainda em escrita (B-02)
- [x] **Correlação de `pipeline_id`** + leitura de conteúdo sanitizado via sidecar `.record.json` (B-03)
- [x] **B-04 / B-05 / B-08 / B-09** — `UnboundLocalError`, especialista ativo em dev, `mypy` e `ruff` verdes no CI
- [x] **B-06 / B-07** — alias `ambiguo`/`ambíguo` retrocompatível e timestamps UTC aware
- [x] **B-10** — `/health` e `/metrics` (Prometheus exposition 0.0.4, stdlib) expostos e com anotações de scrape nos pods
- [x] **B-11** — calibração de confiança do Triador + palavras-chave extensíveis (`PALAVRAS_CHAVE_PATH`)
- [x] **Hardening** — redação ampliada e extensível, log JSON seguro, escape HTML no Handoff, PSS, least-privilege RBAC, NetworkPolicy e isolamento `/data/in`
- [x] **LLM local & KB plugável** — `LLM_BASE_URL` (Ollama/vLLM/LiteLLM), prompt hardening `<INCIDENT_LOG>`, `BASE_CONHECIMENTO_PATH`
- [x] **Ingest HTTP/Alertmanager & resiliência** — `redator.ingest` (`POST /ingest`, `/alerts/alertmanager`), autenticação Bearer fail-closed fora de local (S-04), rate limit por IP ligado por padrão em produção (120 req/60s, `INGEST_RATE_MAX`/`INGEST_RATE_WINDOW`), timeout de leitura (408) e retenção por `RETENTION_DAYS`
- [x] **Helm chart GitOps-ready** — `charts/incident-pipeline/` com `existingSecret`, `ServiceMonitor` e `PrometheusRule`
- [x] **B-18 — Helm é o caminho único de deploy** (kustomize removido; paridade testada em `test_paridade_deploy.py`)
- [x] **B-16 / B-19 — auto-monitoramento**: `ServiceMonitor` (4 targets `up`) e regras `IncidentPipelineFalhas`, `IncidentPipelineRetryPreso`, `IncidentPipelineSemScrape`
- [x] **B-24 — título do alerta com identidade** (`alertname` + componente) e **B-25 — prompt de execução no rodapé** (só metadados)
- [x] CI/CD: teste, lint, typecheck, Helm lint, E2E, Trivy, pip-audit, build de imagem e **release por tag** (imagem versionada + deploy-prod)
- [x] Licença Apache 2.0

### Próximo

- [ ] **B-12**: elevar cobertura dos caminhos CLI dos agentes de ~50% para 80%

### Depois

- [ ] Streaming no Redator para logs >50 MB
- [ ] Fase 2: S3 (retenção) + Kafka (múltiplas réplicas por agente) — só
      quando o PVC `ReadWriteOnce` ou a retenção doerem de verdade
- [ ] HPA/KEDA (ADR 005) — réplicas estáticas hoje

### Fora de escopo (descartado)

- ~~Temporal.io~~: resolve orquestração que a coordenação por arquivos já
  resolve; adicionaria dependência pesada sem problema concreto.
- ~~API Gateway (Kong/Traefik)~~: não há API hoje.
- ~~ChatOps~~: o canal de saída já entrega o necessário.

## 🤝 Contribuição

```bash
# 1. Fork + branch
git checkout -b feat/minha-feature

# 2. Desenvolva + testes
make test
make lint
make typecheck

# 3. Commit convencional
git commit -m "feat(redator): adiciona suporte a chave GPG"

# 4. PR + review
```

### Padrões de Commit

| Tipo | Exemplo |
|------|---------|
| `feat` | `feat(triador): adiciona suporte a domínio Kafka` |
| `fix` | `fix(redator): corrige regex JWT` |
| `docs` | `docs: atualiza ADR-003 com S3 lifecycle` |
| `refactor` | `refactor(shared): extrai util de pipeline ID` |
| `test` | `test(handoff): adiciona mock Jira` |

---

## 📄 Licença

Licenciado sob a **Apache License 2.0** — veja [LICENSE](LICENSE).

---

## 🔗 Links Úteis

- **Repo**: https://github.com/iamcflb/incident-pipeline
- **CI/CD**: https://github.com/iamcflb/incident-pipeline/actions
- **ADRs**: [docs/adr/](docs/adr/)
- **GeoFlow API** (projeto irmão): https://github.com/iamcflb/geoflow

---

*Última atualização: 2026-12-11 | Versão: 0.2.0-dev*