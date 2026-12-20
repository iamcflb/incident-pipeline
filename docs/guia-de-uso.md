# Guia de uso

Como usar o Incident Pipeline no dia a dia: enviar um log, acompanhar, ler o
resultado e agir. Se você quer entender *por que* as coisas são assim, veja os
[ADRs](adr/). Se quer saber *o que vem depois*, veja o [backlog](backlog.md).

---

## 1. O que o sistema faz com o seu log

Você joga um log bruto. Ele sai:

1. **Sanitizado** — senhas, tokens, JWTs, chaves AWS, URLs de banco com
   credencial viram `[REDACTED:TIPO]`.
2. **Classificado** — domínio (Airflow, K8s, Hadoop, Spark, Kafka, Database,
   Network, Security), severidade e confiança.
3. **Analisado** — se a classificação for ambígua, ganha causa raiz, solução
   sugerida e runbooks.
4. **Entregue** — vai para o Google Chat (ou Jira/Slack/Email/Teams) com tudo.

O log **original** não é gravado em lugar nenhum depois da redação. O record
guarda só a referência ao arquivo.

---

## 2. Enviar um log

### 2.1 Localmente (sem cluster)

O caminho mais rápido para ver o pipeline funcionando:

```bash
cd incident-pipeline

# Um log de exemplo com segredo
cat > /tmp/bruto.txt <<'EOF'
ERROR - senha=minhasenha123 token=abcxyz
DAG etl_clientes task load failed
Scheduler heartbeat missed
EOF

make run-pipeline
```

Saída esperada: redação, classificação, análise e handoff (`skipped` se não
houver canal configurado — isso é normal).

### 2.2 No cluster (microk8s)

Os agentes observam o PVC. Para enfileirar um incidente, escreva o arquivo em
`/data/in` de qualquer pod:

```bash
# O nome PRECISA começar com "bruto" — é o glob do Redator.
kubectl -n agent-system exec deploy/agent-redator -c redator -- \
  bash -c 'cat > /data/in/bruto_$(date +%Y%m%d_%H%M%S).txt' <<'EOF'
ERROR - senha=minhasenha123 token=abcxyz
DAG etl_clientes task load failed
EOF
```

Use um nome único por incidente. Reutilizar o nome com conteúdo diferente
reprocessa (é o comportamento desejado: conteúdo novo = trabalho novo).

### 2.3 Em volume

Para vários logs de uma vez, copie os arquivos:

```bash
for f in /var/log/meus-logs/*.txt; do
  kubectl -n agent-system cp "$f" \
    agent-system/"$(kubectl -n agent-system get pod -l app=agent-redator -o name | head -1)":/data/in/bruto_"$(basename "$f")" -c redator
done
```

> O teto prático de tamanho é a memória do Redator (256Mi em dev). O Redator lê
> o arquivo inteiro em memória; acima de ~50 MB prefira dividir o log.

---

## 3. Acompanhar

```bash
# O que está na fila
kubectl -n agent-system exec deploy/agent-redator -c redator -- ls -la /data/in

# O que já foi processado
kubectl -n agent-system exec deploy/agent-redator -c redator -- ls -la /data/out

# Log de um agente
kubectl -n agent-system logs deploy/agent-redator -c redator --tail=20
kubectl -n agent-system logs deploy/agent-handoff -c handoff --tail=20

# Saúde de cada agente (sem depender de kubectl)
kubectl -n agent-system port-forward deploy/agent-handoff 8080:8080 &
curl -s localhost:8080/health | python3 -m json.tool
```

O `/health` responde com contadores úteis:

```json
{
  "status": "ok",
  "agent": "handoff",
  "uptime_seconds": 412.3,
  "processados_nesta_sessao": 7,
  "falhas_nesta_sessao": 0,
  "arquivos_conhecidos": 184,
  "em_espera_de_retry": 0
}
```

`em_espera_de_retry > 0` significa que algo está falhando e sendo retentado —
veja o log. `arquivos_conhecidos` é quantos arquivos este agente já processou.

---

## 4. Os quatro artefatos

Para `bruto_001.txt`, a saída é:

```
/data/out/
├── bruto_001_limpo.txt                        # log sanitizado
├── bruto_001_limpo.record.json                # registro completo (auditoria)
├── bruto_001_limpo.classificacao.json         # domínio + severidade
├── bruto_001_limpo.classificacao.analise.json # causa raiz + solução
└── bruto_001_limpo.classificacao.handoff.json # o que foi enviado ao canal
```

O `pipeline_id` é o mesmo em todos — é o que permite juntar as etapas.

### 4.1 `*.classificacao.json`

```json
{
  "dominio": "airflow",
  "confianca": 0.39,
  "severidade": "high",
  "tags": ["dag", "scheduler"],
  "ambíguo": true,
  "timestamp_classificacao": "2026-12-11T01:10:42.918727",
  "agente": "triador",
  "limpo_id": "pipe-20261211011042237-c56bd594fca7-0001"
}
```

| Campo | Leitura |
|-------|---------|
| `dominio` | `airflow`, `kubernetes`, `hadoop`, `spark`, `kafka`, `database`, `network`, `security`, `unknown` |
| `confianca` | 0.0–1.0. Abaixo de `THRESHOLD_CONFIANCA` (0.7) → ambíguo |
| `severidade` | `critical`, `high`, `medium`, `low`, `info` |
| `tags` | palavras-chave que dispararam a classificação |
| `ambíguo` | se `true`, o Especialista analisa antes do handoff |

> **Compatibilidade `ambíguo` / `ambiguo`:** `ClassificacaoOutput` aceita ambas
> as chaves na desserialização (`"ambíguo"` e `"ambiguo"`) e expõe a property
> `classificacao.ambiguo` em Python (B-06 resolvido).

### 4.2 `*.classificacao.analise.json`

```json
{
  "causa_raiz": "Scheduler parado ou sem recursos; Database metadata indisponível",
  "solucao_sugerida": "Reiniciar scheduler/webserver; Verificar conexão DB metadata",
  "acoes_imediatas": ["Reiniciar scheduler/webserver", "..."],
  "acoes_preventivas": ["Monitorar airflow proativamente", "..."],
  "referencias": ["https://runbooks.interno/airflow-scheduler-down"],
  "origem_analise": "fallback estático (KB)",
  "timestamp_analise": "2026-12-11T01:10:43.654659",
  "agente": "especialista",
  "classificacao_id": "pipe-20261211011042237-c56bd594fca7-0001"
}
```

Com `USAR_LLM=false` (default em dev) a análise vem de uma base de
conhecimento estática por domínio — é útil como ponto de partida, **não** é
diagnóstico real do seu incidente. Com `USAR_LLM=true` e chave configurada, o
modelo analisa o log de fato.

O campo `origem_analise` diz qual caminho gerou o texto: `LLM (<modelo>)` ou
`fallback estático (KB)`. O card do Google Chat mostra o mesmo valor em
**Origem da análise**. Se o LLM falhar, o especialista registra `Erro no LLM` no
log e cai no fallback, então o campo acompanha o que realmente aconteceu.

### 4.3 `*.record.json`

O registro de auditoria. Contém tudo na mesma estrutura e termina em
`"status": "handoff_sent"` quando entregue.

```json
{
  "pipeline_id": "pipe-...",
  "bruto": { "conteudo": null, "metadata": { "bruto_ref": "/data/in/bruto_001.txt" } },
  "limpo": { "conteudo": "ERROR - [REDACTED:SENHA] ...", "redacoes_aplicadas": ["senha", "token"] },
  "classificacao": { ... },
  "analise": { ... },
  "handoff": { ... },
  "status": "handoff_sent"
}
```

`status` segue: `pending` → `redacted` → `classified` → `analyzed` →
`handoff_sent`.

**`bruto.conteudo` é sempre `null`.** O log original com segredos não é
persistido; só o caminho (`bruto_ref`). Se você encontrar o bruto ali, é bug.

---

## 5. Configurar o canal de entrega

### Google Chat

1. Na sala: **Apps e integrações → Webhooks → Criar**.
2. Copie a URL (trate como senha: quem tem a URL posta na sua sala).
3. No cluster:

```bash
kubectl -n agent-system patch secret agent-secrets \
  -p "{\"data\":{\"google-chat-webhook-url\":\"$(printf '%s' 'URL_AQUI' | base64 -w0)\"}}"
kubectl -n agent-system rollout restart deploy/agent-handoff
```

O Secret é sempre `agent-secrets` (o caminho kustomize, que anexava sufixo de
hash, foi removido no B-18). Pode conferir:

```bash
kubectl -n agent-system get deploy agent-handoff \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="GOOGLE_CHAT_WEBHOOK_URL")].valueFrom.secretKeyRef.name}'
```

> **O Secret nunca é recriado por deploy:** o chart recebe `existingSecret` e
> não gera `kind: Secret`; `helm upgrade` não apaga credenciais.

### Outros canais

`CANAIS` aceita lista separada por vírgula: `google_chat,slack,jira,email,teams`.
Cada um precisa da variável correspondente (`SLACK_WEBHOOK_URL`, `JIRA_URL` +
`JIRA_USER` + `JIRA_TOKEN`, `SMTP_*`, `TEAMS_WEBHOOK_URL`). Veja `.env.example`.

Se **nenhum** canal entregar, o handoff **falha de propósito**: levanta erro,
não marca o incidente como processado e retenta com backoff. Isso evita o
incidente sumir em silêncio.

---

## 6. Ler o resultado e agir

Um fluxo típico de quem recebeu o alerta:

```bash
# 1. O que chegou?
kubectl -n agent-system exec deploy/agent-redator -c redator -- \
  cat /data/out/bruto_001_limpo.classificacao.analise.json

# 2. O log original está onde?
#    bruto_ref no record diz o caminho; o conteúdo não foi persistido.
kubectl -n agent-system exec deploy/agent-redator -c redator -- \
  python3 -c "import json;d=json.load(open('/data/out/bruto_001_limpo.record.json'));print(d['bruto']['metadata']['bruto_ref'])"

# 3. Foi entregue?
kubectl -n agent-system exec deploy/agent-redator -c redator -- \
  python3 -c "import json;d=json.load(open('/data/out/bruto_001_limpo.record.json'));print(d['status'], d['metadata'].get('handoff_resultados'))"
```

Se `status` não chegou a `handoff_sent`, o `metadata.handoff_resultados` diz
qual canal falhou e por quê.

---

## 7. Reprocessar

O sistema não reprocessa o que já processou (a chave é nome + hash do
conteúdo). Para forçar:

```bash
# Só este arquivo
kubectl -n agent-system exec deploy/agent-redator -c redator -- \
  python3 -c "
import json
p='/data/.state/processed-handoff.json'
d=json.load(open(p))
d['chaves']={k:v for k,v in d['chaves'].items() if 'bruto_001' not in k}
json.dump(d, open(p,'w'))"

# Ou: basta tocar o conteúdo (o hash muda) com um nome de arquivo novo.
```

---

## 8. Problemas comuns

| Sintoma | Causa provável | O que fazer |
|---------|----------------|-------------|
| Nada em `/data/out` | nome do arquivo não começa com `bruto` | Renomeie para `bruto_*.txt` |
| Arquivo fica em `in/` | ainda sendo escrito (settle) | Aguarde ~1–3s; é proteção |
| `em_espera_de_retry` crescendo | canal não configurado ou credencial inválida | `kubectl logs deploy/agent-handoff -c handoff` |
| Handoff nunca entrega | `GOOGLE_CHAT_WEBHOOK_URL` vazio | §5 acima |
| Pod `ErrImagePull` | imagem não está no registry do cluster | veja README §Deploy |
| Código novo não tem efeito | `imagePullPolicy: IfNotPresent` com tag mutável | `rollout restart` (dev já usa `Always`) |
| Classificação sempre `unknown` | log sem palavras-chave conhecidas | veja `PALAVRAS_CHAVE_DOMINIO` no triador |

---

## 9. Limitações conhecidas e dicas de produção

- **Classificação por palavras-chave calibrada (B-11):** a confiança usa hits
  distintos e margem sobre o 2º domínio, e aceita vocabulário extra via
  `PALAVRAS_CHAVE_PATH` (ConfigMap). Ainda assim, revise periodicamente o
  `THRESHOLD_CONFIANCA` para seus logs.
- **Análise sem LLM (`USAR_LLM=false`):** usa a base de conhecimento estática
  (extensível via `BASE_CONHECIMENTO_PATH`). Para diagnóstico real, habilite
  `USAR_LLM=true` apontando para OpenAI, Anthropic ou um endpoint local
  OpenAI-compatible via `LLM_BASE_URL` (Ollama/vLLM/LiteLLM).
- **Ingest HTTP / Alertmanager:** a porta de entrada do cluster é o
  `agent-ingest` (`charts/incident-pipeline/templates/ingest.yaml`), que roda
  `python -m redator.ingest` e atende `POST /ingest` e
  `POST /alerts/alertmanager` na porta **8081** (Bearer auth via
  `ingest-auth-token`; fail-closed: sem token em ambiente não-local o pod não
  fica Ready). **Rate limit por padrão**: fora de ambiente local, 120
  requisições por 60 s por IP — o 121º na janela recebe `429`. Ajuste com
  `INGEST_RATE_MAX`/`INGEST_RATE_WINDOW` (0 desliga, escolha explícita). Exemplo:

  ```bash
  # obtém o IP do Service e o token
  IP=$(kubectl -n agent-system get svc agent-ingest -o jsonpath='{.spec.clusterIP}')
  TOKEN=$(kubectl -n agent-system get secret agent-secrets-<hash> \
    -o jsonpath='{.data.ingest-auth-token}' | base64 -d)

  curl -X POST "http://$IP:8081/ingest" \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: text/plain" \
    --data-binary @alerta.txt
  ```
- **Observabilidade:** todos os agentes expõem `/health` e `/metrics`
  (Prometheus exposition 0.0.4) na mesma porta `HEALTH_PORT` e os pods levam as
  anotações `prometheus.io/scrape|port|path` que o `monitoring/prometheus.yml`
  exige.
- **Retenção do PVC:** `RETENTION_DAYS` no ConfigMap `agent-config`
  (default `0` = desligada) poda artefatos antigos no diretório observado.
- **Múltiplas réplicas:** são seguras contra duplicata (lease + estado
  compartilhado no PVC), desde que o volume seja compartilhado (RWX em multi-nó).
