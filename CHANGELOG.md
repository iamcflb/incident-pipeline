# Changelog

Todas as mudanças relevantes deste projeto. Formato baseado em
[Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/); versionamento
[SemVer](https://semver.org/lang/pt-BR/).

## [Não publicado]

### Corrigido

- **`kubectl apply -k` não apaga mais o Secret (B-21).** O `secretGenerator`
  do `k8s/base/` recriava `agent-secrets` com 16 chaves vazias a cada apply;
  medido: 15 de 16 em branco após um apply, e o handoff em retry infinito
  (2833 tentativas, sem limite) sem nenhuma mensagem apontando a causa. O
  Secret agora é criado pelo CLI ou por SealedSecret/Vault. Removido também
  `k8s/base/config-secrets.yaml`, um Secret vazio fora de `resources`.
- **CLI grava no Secret que os Deployments realmente usam.** Com mais de um
  `agent-secrets-<hash>`, `resolver_secret` escolhia o primeiro em ordem
  alfabética e o webhook ia para o órfão.
- **`set-webhook --canal discord`.** O handoff já enviava para Discord, mas o
  CLI não expunha o canal.
- **User-Agent explícito no CLI.** O default do urllib é bloqueado pela
  Cloudflare do discord.com (`error code: 1010`, HTTP 403); com UA próprio, 204.

### Adicionado

- **Varredura de imagem com Trivy no CI (S-06)**: job `scan-images` constrói
  cada imagem **sem publicar** e bloqueia CVE crítico/alto com correção
  disponível antes do `build-images`. Trivy e gitleaks rodam via **binário
  oficial fixado por checksum SHA-256** (Trivy 0.69.3, gitleaks 8.30.1): a
  gitleaks-action exige license em repos de organização (o job falhava em
  licenciamento, não em achado) e em 03/2026 as tags do trivy-action foram
  envenenadas com um credential stealer — a âncora é o checksum da release
  oficial, conferido antes de executar.
- **Rate limit do ingest ligado por padrão em produção (B-29)**: o handler
  sempre teve a lógica (janela fixa por IP, 429), mas o processo real rodava
  com `rate_max=0`. Fora de ambiente `local` o default agora é 120 req/60s
  por IP; `INGEST_RATE_MAX`/`INGEST_RATE_WINDOW` ajustam (0 desliga
  explicitamente). Declarado no kustomize base, no chart Helm
  (`ingest.rateMax`/`rateWindow`) e no compose (dev com `0` explícito).
- **Landing page** (`docs/index.html`) + workflow `pages.yml`: página única
  autocontida (sem CDN, sem gerador de site), publicada no GitHub Pages.
  Apresenta problema, fluxo, instalação, canais e — principalmente — os
  **limites** (HPA/Kafka/Postgres não implementados).
  Ativação inicial é manual (Settings → Pages → Source: GitHub Actions); ver
  `docs/operacao/publicar-landing-page.md`.
- **`docs/visao.md`** — o que o projeto é, para quem é e para quem **não** é,
  com as limitações de Fase 2 declaradas e o critério de pronto da v1.0.0.
- **`docs/adr/README.md`** — índice com status real de cada ADR
  (implementado / parcial / proposto).
- **`scripts/set_repo_metadata.sh`** — define description, topics e homepage no
  GitHub (o PAT atual não tem escopo de escrita para isso).

### Corrigido

- **Rate limit do ingest estava desligado no processo real (B-29)**: a
  lógica existia no handler (plano 1.4.3) mas o `main()` nunca a ligava.
  Ver "Adicionado" — agora é default protegido fora de local, com contrato
  de testes no fio (`main` → `criar_ingest_server`) e nos manifests.
- **ADRs 002/003/005 prometiam o que não existe.** Estavam "Aceito" sem
  implementação; agora dizem explicitamente o que está pronto e o que não está,
  com data de verificação. O ADR 004 passou a "parcial" (RBAC granular e
  Vault/SealedSecrets não existem; PSS e NetworkPolicy existem).
- **Contagem de testes divergia em 4 documentos** (144, 198, 206). Todos agora
  dizem o mesmo número, com o tempo real de execução.

### Mudado

- **Nome da imagem = ambiente.** A branch `main` publica a imagem `demo`:
  | Origem | Imagem | Ambiente | Secret |
  |---|---|---|---|
  | branch `main` | `demo` | hml / demo | `KUBECONFIG_HML` |
  | branch `dev` | `dev-<sha7>` | development | `KUBECONFIG_DEV` |
  | tag `v*` estável | `<versão>` + `production` | production | `KUBECONFIG_PROD` |

  `production` **só** anda em tag estável: um `v1.0.0-beta.1` publica a versão
  mas não move o ponteiro de produção.
- Novo overlay `k8s/overlays/hml` (2 réplicas, imagem `demo`, `Always`).

### Corrigido

- `flavor: latest=false` no metadata-action. O default (`auto`) publicava
  `latest` em **qualquer** tag, então um beta movia o ponteiro de demo.
- `environment: ${{ matrix.x }}` **não existe** no GitHub Actions: com matriz,
  as três pernas de deploy caíam no mesmo environment e os secrets por
  ambiente não eram lidos. Deploy voltou a ser um job estático por ambiente.
- Overlays `hml` e `prod` não mapeavam `agent-ingest`, que ficaria com a tag do
  manifest base em vez da imagem do ambiente.
- `tests/integration/test_ci_contrato.py`: 9 testes travam o contrato
  branch→overlay→secret→imagem e os guardas de tag.

- Nada ainda. Próximo ciclo: ver o backlog da v1.0.0 em
  [docs/backlog.md](docs/backlog.md).

## [1.0.0-beta.1] — 2026-12-14

Primeiro release com tag e imagem publicados. O escopo abaixo é o que está
**de fato** operável nesta versão.

### Escopo do beta

O beta entrega o **pipeline completo** (sanitização → triagem → análise →
handoff) com quatro formas de entrada e uma de saída, deployável por kustomize
ou Helm.

Credenciais de saída (webhook, Jira, SMTP) **não** vêm preenchidas: sem um
canal configurado, o Handoff retenta em backoff de propósito e o incidente não
é marcado como entregue.

### Adicionado

- **`agent-ingest` no caminho kustomize** (`k8s/base/ingest-deployment.yaml` +
  Service na porta 8081): `POST /ingest` (text/plain ou JSON) e
  `POST /alerts/alertmanager`. Antes existia só no chart Helm, com
  `ingest.enabled: false`, então alimentar o pipeline exigia `kubectl exec`
  escrevendo no PVC.
- **Services no base do kustomize** (`k8s/base/services.yaml`) para os quatro
  agentes e para o ingest. Sem eles o `ServiceMonitor` do Helm não tinha alvo e
  não havia acesso por nome no cluster.
- **Anotações de scrape** (`prometheus.io/scrape|port|path`) nos cinco pods. O
  `/metrics` existia desde a v0.2.0, mas `monitoring/prometheus.yml` descobre
  pods por essas anotações e nenhum manifest as tinha: o endpoint respondia 200
  e nada era coletado.
- **Retenção ligada por ambiente** (`RETENTION_DAYS`, default `0` = desligado).
  O parâmetro existia em `rodar_watcher` e nenhum watcher o passava.
- **`CHANGELOG.md`** e bump para `1.0.0-beta.1` em todos os pacotes e no chart.
- **Teste de invariante código↔manifest** (`tests/integration/test_manifests_codigo.py`):
  toda env lida por `os.getenv` no watcher precisa estar declarada no manifest
  do agente.
- **CI de release**: push de tag `v*` agora roda a suíte, constrói imagem e
  publica a tag versionada que o `deploy-prod` referencia.

### Corrigido

- **Tag de release não produzia artefato.** `build-images` só rodava em
  `refs/heads/main`; como `deploy-prod` depende dele, publicar uma tag pulava
  os dois jobs. O `metadata-action` também não gerava tag a partir da ref de
  release, então `${{ github.ref_name }}` apontava para imagem inexistente.
- **Wiring de LLM ausente no caminho kustomize.** O Especialista lê
  `LLM_BASE_URL`, `OPENAI_API_KEY` e `ANTHROPIC_API_KEY`; o chart Helm
  declarava as três, o `k8s/base` declarava nenhuma. Com `USAR_LLM=true` em
  deploy kustomize, a análise caía silenciosamente no fallback estático e era
  registrada como se fosse do modelo.
- **Configurações inalcançáveis em produção.** `PADROES_CUSTOMIZADOS`,
  `PADROES_CUSTOMIZADOS_PATH` e `PALAVRAS_CHAVE_PATH` eram lidas pelo código e
  não existiam em manifest algum; agora vêm do ConfigMap `agent-config`
  (`optional: true`).
- **NetworkPolicy** libera ingress na 8081 para o ingest e inclui o pod no
  seletor de saúde.

### Limitações conhecidas deste beta

Declaradas para não serem descobertas em produção:

- **Credenciais vazias.** Webhook, Jira e SMTP vêm do Secret e o Secret é
  gerado vazio pelo kustomize. Configure com `scripts/incident_pipeline_cli.py`
  (`set-webhook`/`set-llm`) ou fora do kustomize (SealedSecret/Vault).
  Reaplicar `kubectl apply -k` **zera** o secret gerado.
- **Dois caminhos de deploy que divergem.** Helm (`charts/incident-pipeline`) e
  kustomize (`k8s/`) não têm paridade garantida. O teste de invariante cobre a
  paridade *código↔manifest do kustomize*; a paridade Helm↔kustomize é
  manual.
- **Sem HPA/KEDA.** O overlay `prod` usa réplicas estáticas (3/3/2/3).
  Escalonamento automático do ADR 005 não está implementado.
- **PVC `ReadWriteOnce`.** Todos os agentes precisam cair no mesmo nó; não há
  suporte a multi-nó (S3/RWX estão na Fase 2).
- **Sem coleta de métricas pronta no cluster.** As anotações existem, mas o
  Prometheus precisa estar no cluster e o `ServiceMonitor` (Helm,
  `metrics.serviceMonitor.enabled: false`) ainda desligado por padrão.
- **Timeout do cliente LLM** é o default do SDK (10 min). Um modelo lento trava
  a fila em vez de cair no fallback — B-15 no backlog.
- **Cobertura de testes ~76%**, com `main.py` dos agentes entre 50% e 73%.

### Segurança

- Redação ampliada e extensível, escape HTML no Handoff, log JSON seguro,
  PSS (`runAsNonRoot`, `readOnlyRootFilesystem`, `seccompProfile`), RBAC
  least-privilege sem leitura de Secrets, NetworkPolicy default-deny e
  isolamento de `/data/in` (apenas Redator e ingest montam logs brutos).
