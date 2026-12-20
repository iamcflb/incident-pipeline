# Backlog

Estado em **2026-12-20**: **v1.0.1** (tags `v1.0.0` e `v1.0.1`, `main`; a
1.0.1 é só o fix do alerta de scrape). 372 testes, `ruff`
e `mypy` verdes, `helm lint` + `helm template`, CI verde e `make e2e` validando
entrega real. Itens **B-01 a B-11** resolvidos; a rodada da 1.0.0 fechou **B-14,
B-15, B-16, B-18, B-19, B-21, B-22, B-24, B-25 e B-29**. Seguem abertos **B-12**
(cobertura 58–74%, meta 80%, P1), **B-13** (logs do pod), **B-17** (config
centralizada), **B-20** (`doctor` no cluster) e os de segurança do plano
(**B-30 a B-34**). Os itens de Fase 2 ficam para depois da 1.0.

Escopo declarado da versão: [CHANGELOG.md](../CHANGELOG.md) e
[docs/release-v1.0.0.md](release-v1.0.0.md).

**Depois da 1.0.1:** a ordem dos próximos ciclos (S segurança → C contexto →
D dívida técnica) está em [docs/ciclos.md](ciclos.md). Este arquivo guarda os
itens; o `ciclos.md` guarda a ordem e o critério de pronto.

## Corrigido depois da auditoria (2026-12-10)

Estes vieram da auditoria de corretude e estão resolvidos, cada um com teste de
regressão em `shared/tests/test_regressoes.py`:

| Item | O que era | Correção |
|------|-----------|----------|
| Vazamento de segredo | `record.json` gravava `bruto.conteudo` **não redatado** no PVC compartilhado — o segredo removido do `.txt` continuava legível | `BrutoInput.conteudo` agora é opcional e o Redator grava só `metadata["bruto_ref"]` |
| Handoff silencioso | nenhum canal entregue → retornava dict de erro, watcher marcava como processado, incidente morria sem ticket e sem retry | `HandoffNaoEntregue` levantada; watcher não marca e retenta |
| Imagem sem canal | `slack-sdk`/`jira` são extras; Dockerfile instalava sem extras → prod **nunca** entregaria | `pip install -e './agents/handoff[slack,jira]'` |
| Escrita não atômica | `salvar_json` e o `.txt` do redator expunham arquivo pela metade (reproduzido: 23 `JSONDecodeError`) | tmp + `os.replace` nos dois; 0 truncamentos |
| Estado perdendo chaves | duas réplicas sobrescreviam o arquivo inteiro (lost update) | `_salvar` relê o disco e faz merge; chave recém-marcada protegida da poda |
| Filtro engolindo arquivo | exceção em `deve_processar` (JSON truncado) pulava o incidente para sempre | conta falha e entra em backoff |
| Redator sem dir de saída | `mountPath: /data` esconde o `/data/out` da imagem → `FileNotFoundError` | `mkdir(parents=True)` antes de gravar |
| e2e falso-verde | validava existência de arquivo, passava com 0 entregas | sobe webhook local e exige mensagem recebida |

Todos os itens da auditoria (**B-01** a **B-11**) estão resolvidos abaixo e
cobertos por testes automatizados no CI.

---

Cada item traz a evidência que o sustenta. Nada aqui é hipótese: os itens com
"reproduzido" foram executados contra o código desta árvore.

---

## P0 — corretude (o pipeline mente sobre seu próprio estado)

### B-01 · Handoff duplica tickets com múltiplas réplicas — **RESOLVIDO**
**Evidência do bug (medida no cluster, antes do fix):** 3 réplicas do handoff
no mesmo PVC receberam o mesmo incidente e fizeram **3 entregas** ao webhook,
de 3 pods distintos (IPs de pod, efêmeros do cluster). Três tickets no Jira.

**Correção:** lease por arquivo em `shared/src/agent_shared/leases.py`.
`os.mkdir` é atômico no filesystem, então entre N réplicas exatamente uma cria o
diretório de lease e as demais recebem `FileExistsError` → não processam. O
lease tem TTL (600s) porque um pod pode morrer no meio do processamento; um
lease expirado é tomado via `os.rename` (também atômico, um só vence).

**Medido no cluster, depois:** mesmas 3 réplicas, mesmo incidente → **1
entrega**. Logs mostram uma réplica com `concluido:` e as outras com
`lease ocupado por outra replica`.

**Duas metades que precisam coexistir** (descoberto escrevendo o teste):
- o **lease** impede processamento *simultâneo*;
- o **estado compartilhado** (`/data/.state/processed-<agente>.json`, um por
  agente, no PVC) impede processamento *sequencial* — B pega o lease depois de
  A liberar, mas vê a chave marcada e não reprocessa.
Se alguém der um arquivo de estado por pod, a duplicata sequencial volta.
Está coberto por `test_estado_por_pod_duplica_mesmo_com_lease`.

**Também corrigido no caminho:** `ja_processado` relê o disco. Antes, uma
réplica que subiu antes não via a chave que a outra gravou, e reprocessava.

**Aceite cumprido:** dois pods do handoff, mesma classificação, exatamente um
`*.handoff.json` e uma chamada ao canal.

### B-02 · `salvar_json` não é atômico → leitor pode ler JSON truncado — **RESOLVIDO**
**Evidência:** 200 leituras concorrentes a 20 escritas produziam **23
`JSONDecodeError`**. `salvar_json` fazia `open(w)` direto no destino.

**Correção (duas partes):**
1. `salvar_json` e o `.txt` do Redator gravam em tmp e publicam com
   `os.replace`, que é atômico no mesmo filesystem. Medido depois: **0**
   truncamentos, nenhum tmp órfão.
2. **Settle**: a varredura só processa arquivo cujo tamanho/mtime parou de
   mudar por 1s (`SETTLE_SEGUNDOS_DEFAULT`). Sem isso, um log de 2 MB podia
   ser visto com 300 KB, ter o hash congelado no meio da escrita e ser
   classificado pela metade — e o prefixo podia ainda conter segredo.

**Aceite cumprido:** teste com escritor e leitor concorrentes sem erro; teste
de arquivo crescendo entre varreduras não processa. Desligando o settle, 5
testes falham, incluindo `processou arquivo em escrita`.

**Custo:** +1s de latência por arquivo. Irrelevante para um pipeline que já
faz polling de 2s.

### B-03 · `record.json` para em `redacted` e a correlação por `pipeline_id` não liga — **RESOLVIDO**
**Evidência:** no e2e o record terminava `"status": "redacted"` com
`classificacao`, `analise` e `handoff` todos `null`, e os ids não fechavam:
```
record.pipeline_id     : pipe-...51971-0ae5026c64fd-0001
classificacao.limpo_id : pipe-...52661-1542d8ba5d59-0001
```

**Causa:** o triador gerava um id novo a partir do conteúdo limpo; e a
atualização do record só rodava para entradas `.json`, enquanto o watcher
sempre passa `.txt`. Pior: quando rodava, fazia `salvar_json(entrada_path,
record)` — gravaria JSON em cima do `.txt` se o caminho batesse.

**Correção:**
- `caminho_record()` mapeia qualquer artefato da cadeia para o mesmo sidecar
  `.record.json` (bruto, limpo, classificação, análise, handoff) — nenhuma
  etapa precisa receber caminho extra;
- o triador **herda** o id via `ler_pipeline_id()`;
- `atualizar_record_sidecar()` avança o status sem tocar no arquivo de entrada.

**Aceite cumprido:** record, classificação e análise com o **mesmo**
`pipeline_id`; record termina em `handoff_sent` com `handoff_resultados`
preenchido. Verificado local e no cluster.

### B-04 · `UnboundLocalError` no especialista quando o input é `*.record.json` não-válido — **RESOLVIDO**
**Correção aplicada:** `record: PipelineRecord | None = None` inicializado antes do
`try` em `agents/especialista/src/especialista/main.py` e checagem por `if record is not None`.
Também corrigido no PR #2 (`fix/watcher-sidecar-content`) o carregamento de
`record.limpo.conteudo` via `caminho_record()` quando o watcher recebe `*.classificacao.json`.

### B-05 · Especialista com 0 réplicas em dev: classificação ambígua nunca é analisada — **RESOLVIDO**
**Correção aplicada:** `k8s/overlays/dev/kustomization.yaml` (e `charts/incident-pipeline/values.yaml`)
mantêm `agent-especialista` com `replicas: 1` e `usar_llm: false` por padrão em dev.

---

## P1 — contrato e ergonomia

### B-06 · Campo `ambíguo` com acento na API e no JSON — **RESOLVIDO**
**Correção aplicada (PR #4):** `ClassificacaoOutput` aceita `"ambíguo"` e `"ambiguo"` via
`AliasChoices("ambíguo", "ambiguo")` + `populate_by_name=True` e expõe property
`ambiguo` retrocompatível em `shared/src/agent_shared/schemas.py`. Coberto em
`shared/tests/test_metrics_and_contract.py`.

### B-07 · `datetime.utcnow()` deprecado em toda a base — **RESOLVIDO**
**Correção aplicada (PR #4):** substituídos todos os `datetime.utcnow` por `_agora_utc()`
(`datetime.now(UTC)`) em `shared/src/agent_shared/schemas.py`. Zero `DeprecationWarning`.

### B-08 · 14 erros de mypy, todos pré-existentes — **RESOLVIDO**
**Correção aplicada:** `make typecheck` verde em todos os 5 pacotes (`shared` e 4 agentes) e
ativo como gate no CI.

### B-09 · Ruff: 17 avisos `BLE001` (except genérico) — **RESOLVIDO**
**Correção aplicada:** `make lint` verde em todos os pacotes, `tests/integration` e `scripts`
e ativo como gate no CI.

---

## P2 — o que falta para o produto ser útil de verdade

### B-10 · Nenhuma métrica Prometheus existe — **RESOLVIDO**
**Correção aplicada (PR #4 + PR #5):** `GET /metrics` (Prometheus exposition 0.0.4, stdlib)
implementado em `shared/src/agent_shared/health.py` lendo `Varredura.stats()`
(`agent_pipeline_processed_total`, `agent_pipeline_failures_total`,
`agent_pipeline_retry_pending`, `agent_pipeline_known_files`,
`agent_pipeline_uptime_seconds`) + `ServiceMonitor` opcional no Helm chart
(`charts/incident-pipeline/templates/servicemonitor.yaml`).

### B-11 · Qualidade da classificação é uma heurística frágil — **RESOLVIDO**
**Correção aplicada (PR #7):** fórmula calibrada por presença de termos distintos + margem
sobre o 2º domínio (`(hits / (hits + 1.0)) * (0.5 + 0.5 * (hits / (hits + segundo)))`),
deduplicação de `tags` e suporte a keywords externas via `PALAVRAS_CHAVE_PATH` em
`agents/triador/src/triador/main.py`. Coberto em `agents/triador/tests/test_triador_calibracao.py`.

### B-12 · Cobertura dos agentes em 48–56% — **ABERTO**
**Evidência:** cobertura concentrada nos caminhos CLI (`main()` / `argparse`).
Meta: 80% nos quatro agentes.

---

## Melhorias extras entregues no ciclo v0.2.0

- **Segurança & hardening (PR #1 e PR #3):** redação ampliada (PEM, Bearer/Basic, JDBC, XML, tokens GitHub/GitLab/OpenAI, webhooks) + padrões customizados (`PADROES_CUSTOMIZADOS_PATH`), log JSON via `json.dumps`, escape HTML/URL no Handoff, PSS completo, least-privilege RBAC, `NetworkPolicy` default-deny, isolamento `subPath: in` e Dockerfiles multi-stage sem `gcc`.
- **LLM local & KB plugável (PR #7):** `LLM_BASE_URL` OpenAI-compatible (Ollama/vLLM/LiteLLM), delimitação `<INCIDENT_LOG>` anti-prompt-injection e `BASE_CONHECIMENTO_PATH` (arquivo ou diretório JSON).
- **Ingest HTTP/Alertmanager, retenção e rede (PR #6):** `agents/redator/src/redator/ingest.py` (`GET /health`, `POST /ingest`, `POST /alerts/alertmanager`), poda por `RETENTION_DAYS` em `shared/src/agent_shared/retention.py` e `HTTP_IP_FAMILY` em `agents/handoff/src/handoff/http_client.py`.
- **Helm chart GitOps-ready (PR #5):** `charts/incident-pipeline/` com `existingSecret`, PSS, `NetworkPolicy`, ConfigMaps plugáveis e `ServiceMonitor`.

---

## P3 — operação e validação em ambiente real (2026-12-11)

### Entregue nesta rodada

- **Validação ponta a ponta no microk8s local** com alertas reais do Alertmanager de HML (`POST /alerts/alertmanager` via `port-forward` somente leitura). Runbook em [operacao/teste-e2e-microk8s-local.md](operacao/teste-e2e-microk8s-local.md).
- **LLM real via OpenRouter**, com a análise saindo do modelo e não do fallback estático. Resiliência a modelos de raciocínio: `<think>`, cercas ` ```json `, `response_format` com repetição sem o parâmetro (`6c3703b`). Modelo em uso desde 2026-12-20: `nvidia/nemotron-3.5-lightning:free` — o `nemotron-3-ultra-550b-a55b:free` passou a retornar HTTP 400 (`DEGRADED function cannot be invoked` no provedor Nvidia), e o switch é por `make`/CLI (`set-llm --model …`), não por edição de manifest.
- **Origem da análise visível:** campo `origem_analise` em `AnaliseEspecialistaOutput` e `HandoffPayload`, exibido no card como **Origem da análise** (`4079888`).
- **Prompt SRE:** `solucao_sugerida` separada de `acoes_imediatas`, sem placeholders (`<host>`), sem nomes ou seletores inventados (`488e128`, `4079888`).
- **Ingest com status dict:** `/api/v2/alerts` do Alertmanager devolve `status` como objeto; normalizado para `firing` (`6e563ca`).
- **`incident-pipeline-cli`:** `doctor`, `set-llm`, `set-webhook` e `check-sources`, com teste antes de gravar no Secret. Referência em [operacao/incident-pipeline-cli.md](operacao/incident-pipeline-cli.md) (`9e3db4a`).

### Abertos (atualizado em 2026-12-20)

- **B-13 · Enriquecer a análise com logs do pod.** Hoje o LLM só vê o alerta. Próximo passo: buscar os últimos logs do pod (Loki ou `pods/log` com RBAC read-only e allowlist de namespace) e passar pelo Redator **antes** de enviar ao modelo. B-14 já está resolvido.
- **B-17 · Configuração centralizada.** Hoje a configuração se espalha por envs, Secret e values do Helm. Evolução: um `pipeline-config` único (ConfigMap para o não secreto, Secret para credenciais), com o `doctor` rodando também dentro do cluster.
- **B-20 · `doctor` dentro do cluster** (Job/CronJob de preflight).
- **B-12 · Cobertura 80%** (medido: shared 87%, redator 72%, triador 58%, especialista 69%, handoff 74%).
- **B-30 a B-34** — itens do plano de segurança (PII/entropia, guardrails de saída, SSRF, regras `S`, HMAC no webhook).

> **Resolvidos depois de escritos:** B-14 (política de dados — `docs/politica-dados-llm.md`),
> B-15 (timeout — `LLM_TIMEOUT_SECONDS`), B-16 (alertas da ferramenta),
> B-19 (ServiceMonitor). Ver a seção "Ciclo v1.0.0" acima.

### Fora de escopo nesta rodada

- Push para o repositório upstream `iamcflb/incident-pipeline` e tag `v0.2.0`: dependem de decisão explícita.
- `docs/` e `ops/` de outras sessões podem citar namespaces e caminhos antigos.

---

## Ciclo v1.0.0 — candidatos

Base: o beta.1 fechou a lacuna que impedia alguém de fora de alimentar o
pipeline (ingest + Services + scrape no kustomize) e entregou o ambiente local
(`make demo`, sem credencial). O que segue é o que diferencia "roda no meu
cluster" de "opera em produção".

**RESOLVIDO no beta.1 — o "kubectl apply fantasma".** O apply do kustomize
deste repo caía no cluster **errado**: `make deploy-dev` usava o `kubectl` do
PATH, que aqui aponta para `k3d-theseed-k8s` (contexto de outro projeto) e tem
um `agent-system` de 40 dias com o manifest antigo. Daí `spec.selector: field is
immutable` aparecendo "sem ter sido chamado". Corrigido: `KUBECTL` default é
`microk8s kubectl` e todo alvo que escreve no cluster passa por
`checar-contexto`. Restos criados no cluster alheio foram removidos.

**Evidência nova (beta.1):** nesta rodada, *todos* os bugs de configuração
nasceram da divergência Helm x kustomize — LLM (`LLM_BASE_URL`,
`OPENAI_API_KEY`), `PADROES_CUSTOMIZADOS`, `PALAVRAS_CHAVE_PATH`,
`RETENTION_DAYS`, `DISCORD_WEBHOOK_URL`, ingest e Services existindo só de um
lado. Isso promove **B-18** de "candidato" para o primeiro item de P0.

### RESOLVIDO em 2026-12-19 — B-21 foi maior do que "risco futuro"

**B-21 não era ameaça, era o estado atual.** O `secretGenerator` com 16 chaves
vazias no `k8s/base/` recriava o Secret a cada `apply -k`. Medido: 15 de 16
chaves em branco após um apply; o handoff entrou em retry infinito (**2833
tentativas**, uma a cada 60s, sem limite) e nada apontava o Secret como causa.

Resolvido removendo o `secretGenerator` do kustomize: o Secret agora é criado
pelo CLI (`set-webhook`, `set-llm`) ou por SealedSecret/Vault, e `apply -k` não
o toca. Verificado: webhook de 121 bytes sobrevive a `apply -k`.

Dois bugs adjacentes, encontrados no caminho:

- **`resolver_secret` gravava no Secret errado.** Com dois `agent-secrets-<hash>`,
  escolhia o primeiro em ordem alfabética. O webhook foi para
  `agent-secrets-ck8hc7hm5c` enquanto os Deployments usavam `...-dt58hgb65t`.
  Agora resolve pelo que os Deployments referenciam.
- **CLI sem `--canal discord`.** O handoff enviava e o Secret tinha a chave, mas
  não havia caminho suportado para configurar. Adicionado.
- **`User-Agent` do urllib bloqueado pela Cloudflare** (discord.com, `1010`/403).
  O teste de webhook recusou gravar o Secret por isso — comportamento correto.
  UA agora explícito no CLI; o handoff usa `requests` e não é bloqueado.

**Novo item aberto:** `agent-secrets` no cluster existia só com sufixo de hash
(herança do `secretGenerator`), então o `secretKeyRef` literal `agent-secrets`
apontava para Secret inexistente e o env chegava vazio — `optional: true`
escondia o problema. Corrigido criando o Secret canônico; o órfão foi removido.
**Falta:** garantir que o CLI sempre crie o nome canônico, não o com hash.

### P0 — sem isso, não é 1.0

- **B-18 · Um único caminho de deploy — RESOLVIDO em 2026-12-19.** Helm é o
  caminho único; `k8s/` (kustomize) foi removido.

  **Divergência medida antes de remover:** 11 vars só no kustomize
  (`LLM_BASE_URL`, `LLM_TIMEOUT_SEGUNDOS`, `LLM_MAX_TENTATIVAS`,
  `DISCORD_WEBHOOK_URL`, `RETENTION_DAYS`, `LOKI_URL`, `PADROES_CUSTOMIZADOS`,
  `PADROES_CUSTOMIZADOS_PATH`, `PALAVRAS_CHAVE_PATH`,
  `BASE_CONHECIMENTO_PATH`, `HANDOFF_ESPERA_ANALISE_SEGUNDOS`) e 8 só no Helm
  (`SMTP_*`, `EMAIL_*`, `TEAMS_WEBHOOK_URL`, `HTTP_IP_FAMILY`).

  **Armadilhas da migração, todas encontradas na prática:**
  - Recursos existentes tinham `managed-by: kustomize`; o Helm recusa adotar
    sem as labels `app.kubernetes.io/managed-by=Helm` e as anotações
    `meta.helm.sh/release-*`. Adoção feita recurso a recurso.
  - O merge falhou com `valueFrom may not be specified when value is not
    empty`: o env antigo tinha `value`, o novo tem `valueFrom`. Limpar o array
    `env` antes do upgrade resolveu.
  - `agent-ingest` usa a imagem do redator — o Helm reproduz isso via
    `ingest.enabled`, sem entrada `images:` separada.

  **Prevenção:** `tests/integration/test_paridade_deploy.py` falha se `k8s/`
  reaparecer, se o chart criar um `Secret` (o B-21 do kustomize) ou se alguma
  env lida pelo watcher ficar fora do chart.

  **Ambientes:** `charts/incident-pipeline/values-dev.yaml` (este cluster) e
  `values-prod.yaml`. `make deploy-dev` usa Helm.

  **Por que Helm e não kustomize** (a pergunta do operador): kustomize não é
  amador — é CNCF e embutido no kubectl. A diferença é o objetivo: kustomize
  aplica os MESMOS manifests com deltas; Helm **empacota** um produto
  instalável por terceiro, versionável e com values documentados. Era o
  requisito de "rodar em qualquer k8s".
- **B-14 · Política de dados para LLM externo.** Bloqueia uso com alertas reais
  de produção: definir o que pode sair da rede, qual provedor é aceito e como
  auditar a origem da análise.
- **B-15 · Timeout explícito no cliente LLM.** O default do SDK (10 min) trava
  a fila; precisa de limite curto + uma tentativa + fallback.
- **B-21 · Gestão de secret que não zera.** Hoje `kubectl apply -k` regenera
  o Secret vazio e apaga o webhook. Enquanto isso existir, todo deploy é um
  incidente esperando acontecer. Opções: `secretGenerator` fora do overlay de
  prod, `hash` desligado com `SealedSecret`, ou um `doctor` que falha o apply
  quando o secret está vazio.
- **B-22 · Paridade de canais entre k8s e compose.** Hoje o compose entrega em
  Google Chat e Discord por padrão (sink local); o cluster tem `CANAIS` fixo em
  `google_chat` e o Discord exige preencher o secret à mão. Alinhar o default e
  documentar o caminho único.

- **B-14 · Política de dados para LLM externo — RESOLVIDO.** Documentada em
  `docs/politica-dados-llm.md` (opt-in `USAR_LLM=false`, sanitização obrigatória,
  classificação de provedores e auditoria via `origem_analise`).
- **B-15 · Timeout explícito no cliente LLM — RESOLVIDO.** `LLM_TIMEOUT_SECONDS`
  (default `60`) e `LLM_MAX_RETRIES` (default `1`) passados ao cliente OpenAI/Anthropic.
  **Com a remoção do kustomize, a declaração vive só no Helm** (`deployments.yaml`
  + `values.yaml`); o watcher aceita também os nomes antigos em português
  (`LLM_TIMEOUT_SEGUNDOS`/`LLM_MAX_TENTATIVAS`) para não quebrar deploy existente.
- **B-21 · Gestão de secret que não zera — RESOLVIDO de forma estrutural.**
  Com o caminho único, o chart não cria `Secret`: ele recebe `existingSecret`.
  O `$patch: delete` do overlay de prod deixou de ser necessário, e
  `test_chart_nao_cria_secret` impede que um Secret vazio volte.
- **B-22 · Paridade de canais — RESOLVIDO.** `DISCORD_WEBHOOK_URL` no Helm
  (`deployments.yaml` e `values.yaml`), alinhando compose e chart. O default de
  `CANAIS` subiu para `discord` (o canal efetivamente configurado); Google Chat
  continua suportado.

### RESOLVIDO em 2026-12-19 — B-25 · prompt de execução no rodapé

O card entregue respondia "o que quebrou", não "como corrigir". Agora o rodapé
traz um prompt curto para quem for agir:

    🤖 KubePodCrashLooping em alloy-zk85j

**Decisão A**: só metadados e resultado da análise (alertname, componente,
severidade, causa raiz, solução). O log cru **nunca** entra — é o mesmo vetor de
prompt injection que o `<INCIDENT_LOG>` do especialista já protege. Há teste de
regressão que falha se alguém adicionar o log ao prompt.

**Congelado**: base64 e link de URL. O rodapé é lido por humano; texto claro é
auditável.

**Bug pré-existente corrigido**: o embed confiava nos limites por campo e um
card com análise completa chegou a **7369 chars**, acima do teto de 6000 do
Discord — que recusa a **mensagem inteira** (50035), não só o excesso. Agora há
orçamento de texto e o excedente sai da descrição.

### P1 — observabilidade e operação

- **B-16 · Alertas sobre a própria ferramenta — RESOLVIDO (2026-12-20).**
  `charts/incident-pipeline/templates/prometheusrule.yaml` com
  `IncidentPipelineFalhas` (`increase(agent_pipeline_failures_total[15m]) > 0`,
  `for: 10m`), `IncidentPipelineRetryPreso` (`retry_pending > 0`, `for: 15m`) e
  `IncidentPipelineSemScrape`
  (`up{job=~"agent-(redator|triador|especialista|handoff)"} == 0`).
  **O seletor do terceiro estava errado na v1.0.0** e foi corrigido na
  v1.0.1: a expressão era `up{job=~".*incident-pipeline.*"}`, mas o Prometheus
  operador nomeia o job pelo **nome do Service** (`agent-redator`, …), então
  ela casava **zero séries** e o alerta nunca dispararia. Medido contra o
  Prometheus do cluster: 0 séries com o regex antigo, 4 com o novo.
  **Testado de verdade:** quebrei o webhook do Discord, injetei alerta,
  `failures` subiu para 4 e as duas regras entraram em `pending` com 1 alerta
  cada; restaurei o webhook e voltou `1 sucesso`, `retry_pending=0`.
- **B-19 · ServiceMonitor ligado — RESOLVIDO (2026-12-20).** `metrics.serviceMonitor.enabled=true`
  em `values-dev.yaml` e `values-prod.yaml`, com `labels.release: obs` (o
  Prometheus deste cluster seleciona por esse label). **Corrigido no caminho:**
  o seletor do ServiceMonitor casava também o `agent-ingest`, que só expõe
  `/health` (não `/metrics`) — isso criaria um target `down` permanente. Agora
  há `matchExpressions` restringindo a `component in [redator, triador,
  especialista, handoff]`. Verificado no Prometheus: **4 targets, 4 `up`**.
- **B-20 · `doctor` dentro do cluster.** O CLI roda na máquina do operador; um
  Job/CronJob de preflight detectaria secret vazio e canal quebrado sem
  `kubectl exec`.
- **B-17 · Configuração centralizada** (`pipeline-config`: ConfigMap + Secret),
  pré-requisito do item acima.
- **B-23 · Dashboard por métrica real.** O dashboard anterior pedia métricas
  que não existem (`agent_pipeline_duration_seconds_bucket`,
  `agent_redator_redactions_total`, `agent_handoff_sent_total`,
  `kube_pod_info`) e mostrava "No data". Agora usa as 5 métricas reais; falta
  instrumentar as que seriam úteis (latência por etapa, taxa de entrega por
  canal, classificações por domínio) no código, não só no painel.
- **B-12 · Cobertura 50–73% → 80%** nos `main.py` dos agentes.

### P2 — escala e volume

- **HPA/KEDA (ADR 005)** ou remover a promessa da doc (feito no README do beta,
  removido do ADR ainda pendente).
- **PVC `ReadWriteOnce` → RWX ou S3.** Todos os agentes precisam cair no mesmo
  nó hoje.
- **Streaming no Redator** para logs > 50 MB.
- **B-13 · Enriquecer a análise com logs do pod** (depende de B-14).

### P3 — release engineering

- Publicar o histórico `v0.1.0`/`v0.2.0` no remoto (hoje não há tag remota).
- Release notes geradas, SBOM e assinatura de imagem (cosign).
- Fixar `actions/*` por SHA.

---

## Fora de escopo deste ciclo (Fase 2)

- Streaming no Redator para logs >50 MB.
- S3/Kafka (ADR 002 Fase 2): retomar quando o PVC `ReadWriteOnce` limitar escala multi-nó.
- HPA/KEDA (ADR 005): depende de fila compartilhada/Kafka para escalar réplicas além de PVC RWO.

---

## Plano de segurança (2026-12-16) — itens resolvidos nesta árvore

Origem: "Plano de ação de segurança e execução — incident-pipeline" (base 159c8cf).
Correções de código e testes já aplicadas; o que falta é deployment (segredos reais,
Vault/SealedSecrets, proxy de egress) e o go-live por fase.

### Resolvido

- **S-03 · Lease (fase 1.3)** — três corridas corrigidas em
  `shared/src/agent_shared/leases.py`, cada uma com teste determinístico que
  falhava antes (`TestCorridasDoPlanoSeguranca`):
  1. perdedor da disputa por `rename` recebia Lease e processava em paralelo
     com o vencedor — agora `reivindicar` devolve `None`;
  2. lease sem `dono.json` (fresta de criação) era tomado na hora — agora há
     carência de 5s pelo mtime (`CARENCIA_SEM_DONO_DEFAULT`);
  3. `liberar()` apagava lease de outro dono — agora confere o `dono.json`.
  **Renovação de lease** (fase 1.3.4): processamentos maiores que o TTL
  mantêm o lease vivo via thread renovadora (`_RenovadorLease` no watcher,
  TTL/3 de intervalo). Fase 0 do plano (1 réplica em prod/hml) aplicada nos
  overlays; reverter para N réplicas só depois de deployar este código.
- **S-04 · Ingest fail-closed (fase 1.4)** — `criar_ingest_server` recusa
  subir sem `INGEST_AUTH_TOKEN` quando `INGEST_ENV != local` (RuntimeError no
  boot; pod nunca fica Ready). Rate limit por janela (429) e timeout de
  leitura (408) implementados. k8s base declara `INGEST_ENV=hml`; chart Helm
  usa `hml` com `existingSecret` e `local` sem.
- **S-01 · Redação (fase 1.1)** — padrões novos em
  `shared/src/agent_shared/utils.py`: chaves compostas (`DB_PASSWORD=`,
  `fs.s3a.secret.key=`, `keyStorePassword=`), flags de CLI com espaço
  (`--password X`), properties Spark (`executorEnv.PASSWORD valor`) e webhooks
  (Discord, Teams/Office, Slack, Google Chat). Customizados agora têm
  prioridade sobre os defaults. Corpus: `shared/tests/test_redacao_seguranca.py`.
  **Nota do plano corrigida:** `DB_PASSWORD=` e `keyStorePassword=` JÁ eram
  redatados; os casos que vazavam de fato eram `fs.s3a.secret.key=`,
  `--password X` e webhooks.
- **S-02 · Bruto (fase 1.2)** — Redator apaga o bruto após publicar o
  `_limpo.txt` (`ao_concluir` no watcher, teste em
  `tests/integration/test_bruto_ciclo_vida.py`); falha de processamento move o
  bruto para `<STATE_DIR>/quarentena/`, expirável por `RETENTION_DAYS`.
- **LLM desligado por padrão (fase 0/LLM)** — `EspecialistaConfig.usar_llm`
  agora é `False` na biblioteca (antes `True`: uso fora do k8s ligava LLM sem
  aprovação). Contrato: `shared/tests/test_llm_default.py`.
- **S-06 · CI (fase 3, parcial)** — todas as actions fixadas por SHA,
  `permissions: contents: read` global, job `security-scanning` (gitleaks +
  pip-audit) e job `scan-images` (Trivy constrói sem publicar e bloqueia CVE
  crítico/alto com correção disponível) antes do `build-images`. Contrato:
  `tests/integration/test_ci_seguranca.py`. Pendente no S-06: imagem base por
  digest, SBOM/assinatura (cosign), deploy por digest e GitOps.

### Aberto (das fases 2–4 do plano)

- Restringir ingress/egress por namespaceSelector e proxy de saída (S-05).
- Vault/SealedSecrets + rotação de 90 dias (B-21 relacionado).
- SBOM, assinatura de imagem (cosign) e deploy por digest.
- **Janela at-least-once**: pod morto entre o efeito externo e
  `estado.marcar()` reentrega após o TTL. Mitigação do lado do receptor:
  usar o `pipeline_id` como idempotency key no Jira/canal. Risco aceito até lá.
- Runbook de vazamento e piloto com revisão humana (fase 4).

### Propostas de segurança em avaliação (AppSec, LLM e DevSecOps — 16/dez)

Avaliadas contra o código antes de virar item: nada aqui é hipótese.

- **B-29 · Rate limit do ingest não era ligado em produção — RESOLVIDO**
  O handler tinha a lógica completa (janela fixa por IP, 429, limpeza de
  janelas velhas) e o plano 1.4.3 a descrevia como entregue, mas o `main()` do
  `redator.ingest` nunca passava `rate_limit` para `criar_ingest_server` — o
  processo real rodava sempre com `rate_max=0` ("sem limite", estado que o
  próprio código diz valer só em local). Corrigido em três frentes:
  `resolver_rate_limit()` decide o default (fora de `local`: 120 req/60s por
  IP; `local`: sem limite, dev não paga o imposto; `INGEST_RATE_MAX=0`
  desliga explicitamente; janela ≤ 0 com max > 0 recusa subir), o `main()`
  passa o resultado ao servidor, e kustomize base (`INGEST_RATE_MAX=120`,
  `INGEST_RATE_WINDOW=60`), chart Helm (`ingest.rateMax`/`rateWindow` nos
  values) e compose (`INGEST_RATE_MAX=0` explícito em dev) declaram a env.
  Contrato: `agents/redator/tests/test_ingest_auth.py::TestResolverRateLimit`
  (8 testes, incluindo um que intercepta o `criar_ingest_server` para provar
  que o fio está amarrado) e `test_manifests_seguranca.py::TestRateLimitNoManifesto`
  (6 testes: main liga, base não nasce com 0, values padrão positivo, compose
  declara o zero explícito).
- **B-30 · PII/LGPD e entropia na redação — ABERTO (Média)**
  Hoje a redação é 100% regex por formato (S-01) + truffleHog3 **opcional**
  (`--trufflehog`, `store_true`: OFF por default em todos os ambientes). O
  corpus de S-01 cobre formatos, não conteúdo: faltam (a) mascaramento de
  PII (CPF, e-mail, principals Kerberos, IPs e hostnames internos — § Dados
  e redação do plano); (b) detector de entropia de Shannon como rede de
  segurança para segredos genéricos que nenhum formato cobre (`cfg = <40
  chars>`, base64 sem prefixo). Custo: um slot na camada `redatar_texto`
  (o contrato já aceita `padroes: list[tuple]`); o risco é FP em hex/base64
  legítimo do log — medir antes (plano 1.1.4: FP destrói diagnóstico).
- **B-31 · Output guardrails do Especialista — ABERTO (Média)**
  A saída do LLM já é confinada: extração de JSON isolada
  (`_extrair_json_llm`), schema implícito (erro → fallback estático), campos
  truncados (`[:1000]`, listas ≤ 10×500), anti-injection no system prompt e
  delimitação `<INCIDENT_LOG>` (conteúdo ≤ 4000 chars). Falta para o
  guardrail completo: schema **declarado** (pydantic em vez de KeyError) e
  regra de conteúdo perigoso na `solucao_sugerida` (rejeitar/marcar strings
  com `kubectl delete`, `rm -rf`, `--force`, `curl | sh`). Como o
  Especialista só sugere (o Handoff entrega texto no ticket; nada é
  executado), o guardrail é de **conteúdo do ticket**, não de execução.
- **B-32 · SSRF no `post_webhook` do Handoff — ABERTO (Média, dependente de contexto)**
  `post_webhook` (38 linhas) é um wrapper fino de `requests.post`: não valida
  o IP resolvido do destino; `HTTP_IP_FAMILY` controla família, não destino.
  Hoje o risco é limitado: a URL vem de Secret (webhook do canal), não de
  input do usuário, e o ingress do handoff é default-deny. Se o webhook
  passar a ser configurável por UI/API, a superfície muda de classe — aí o
  bloqueio de IP privado/link-local/metadata (169.254.169.254, 10/8,
  172.16/12, 192.168/16, ::1, fc00::/7, fe80::/10) vira obrigatório,
  resolvendo DNS antes e depois do redirect (`allow_redirects=False`).
  Custo baixo; decidir quando implementar.
- **B-33 · Regras `S` (bandit) no Ruff — ABERTO (Baixa)**
  Medido hoje (ruff 0.17.7, `--select S --isolated`): **7 achados, todos
  benignos e intencionais** — 3× S104 (bind 0.0.0.0 no ingest/health,
  obrigatório em container), 1× S101 (`assert` de narrowing do mypy,
  `watcher.py:220`), 2× S110 (`except: pass` com fallback deliberado).
  Ativar: `select += ["S"]` nos 6 ruff.toml + ~7 `# noqa` justificados
  (ou per-file-ignores). Não achou bug real: é gate de regressão.
- **B-34 · HMAC no webhook do Alertmanager — ABERTO (Média)**
  O `/alerts/alertmanager` usa o mesmo Bearer do `/ingest` (S-04,
  `hmac.compare_digest`). HMAC do corpo (RFC 2104) com segredo por origem +
  timestamp anti-replay é a versão forte do "um token por origem" (§
  Identidade do plano). Não bloqueia: o Alertmanager não assina webhook
  nativamente — precisa de relay/sidecar assinador; avaliar custo
  operacional antes de implementar.
