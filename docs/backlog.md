# Backlog — ciclo de refactor pós v0.1.0

Estado: `main` consolidado após PRs #1–#7 (pré-`v0.2.0`). 184 testes, `ruff` e
`mypy` verdes, `helm lint` + `helm template` e `make e2e` validando entrega real.
Todos os itens **B-01 a B-11** foram resolvidos; resta **B-12** (cobertura CLI)
e itens de Fase 2.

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
- **LLM real via OpenRouter** (`nvidia/nemotron-3-ultra-550b-a55b:free`), com a análise saindo do modelo e não do fallback estático. Resiliência a modelos de raciocínio: `<think>`, cercas ` ```json `, `response_format` com repetição sem o parâmetro (`6c3703b`).
- **Origem da análise visível:** campo `origem_analise` em `AnaliseEspecialistaOutput` e `HandoffPayload`, exibido no card como **Origem da análise** (`4079888`).
- **Prompt SRE:** `solucao_sugerida` separada de `acoes_imediatas`, sem placeholders (`<host>`), sem nomes ou seletores inventados (`488e128`, `4079888`).
- **Ingest com status dict:** `/api/v2/alerts` do Alertmanager devolve `status` como objeto; normalizado para `firing` (`6e563ca`).
- **`incident-pipeline-cli`:** `doctor`, `set-llm`, `set-webhook` e `check-sources`, com teste antes de gravar no Secret. Referência em [operacao/incident-pipeline-cli.md](operacao/incident-pipeline-cli.md) (`9e3db4a`).

### Abertos

- **B-13 · Enriquecer a análise com logs do pod.** Hoje o LLM só vê o alerta. Próximo passo: buscar os últimos logs do pod (Loki ou `pods/log` com RBAC read-only e allowlist de namespace) e passar pelo Redator **antes** de enviar ao modelo. Pré-requisito: B-14.
- **B-14 · Política de dados para LLM externo.** Definir o que pode sair da rede (conteúdo sanitizado do alerta) e se o provedor é aceito. Bloqueia o uso com alertas reais de produção.
- **B-15 · Timeout explícito no cliente LLM.** Hoje vale o padrão do SDK (10 min). Definir um limite curto (ex.: 60 s) e uma tentativa, para cair no fallback em vez de travar a fila.
- **B-16 · Monitorar a própria ferramenta.** Alertas no Prometheus sobre `agent_pipeline_failures_total > 0` e `agent_pipeline_retry_pending > 0` por mais de N minutos. Depende de o `ServiceMonitor` estar ativo no cluster alvo.
- **B-17 · Configuração centralizada.** Hoje a configuração se espalha por envs, Secret e values do Helm. Evolução: um `pipeline-config` único (ConfigMap para o não secreto, Secret para credenciais), com o `doctor` rodando também dentro do cluster.

### Fora de escopo nesta rodada

- Push para o repositório upstream `iamcflb/incident-pipeline` e tag `v0.2.0`: dependem de decisão explícita.
- `docs/` e `ops/` de outras sessões podem citar namespaces e caminhos antigos (ex.: `agent-system`). A referência atual é o namespace `incident-pipeline`.

---

## Fora de escopo deste ciclo (Fase 2)

- Streaming no Redator para logs >50 MB.
- S3/Kafka (ADR 002 Fase 2): retomar quando o PVC `ReadWriteOnce` limitar escala multi-nó.
- HPA/KEDA (ADR 005): depende de fila compartilhada/Kafka para escalar réplicas além de PVC RWO.
