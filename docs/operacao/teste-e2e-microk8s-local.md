# Teste ponta a ponta no microk8s local

Runbook da validação feita em 2026-12-11: o pipeline roda no microk8s da máquina
do engenheiro, alimentado com **alertas reais do Alertmanager de HML** repassados
por `port-forward` somente leitura. Nada é implantado no cluster da Mercedes.

> **Antes de começar:** o conteúdo do alerta, já sanitizado pelo Redator, é
> enviado ao LLM configurado. Com OpenRouter, isso significa sair da sua rede.
> Confirme que essa política vale para o ambiente antes de usar alertas reais.

## 1. Topologia

```
Alertmanager HML  --port-forward (read-only)-->  agent-ingest (:8081)
                                                      |
                                    /data/in  -->  Redator -> Triador -> Especialista -> Handoff
                                                                            |               |
                                                                      OpenRouter        Google Chat
```

| Componente | Função |
|---|---|
| `agent-ingest` | Recebe o webhook do Alertmanager em `POST /alerts/alertmanager` e grava `bruto_am_*.txt` em `/data/in` |
| `agent-redator` | Sanitiza (remove segredos) e grava o `limpo` |
| `agent-triador` | Classifica domínio e severidade |
| `agent-especialista` | Análise de causa raiz (LLM ou fallback estático) |
| `agent-handoff` | Entrega no Google Chat (e demais canais configurados) |

## 2. Pré-requisitos

- microk8s com registry habilitado (`microk8s enable registry`, em `localhost:32000`).
- Docker com acesso ao Docker Hub, ou um mirror (ver §6, `ImagePullBackOff`).
- `kubectl` do microk8s e acesso de leitura ao contexto de HML.
- Chave de inferência do OpenRouter (não serve chave de gerenciamento, ver §6).
- Webhook de um espaço do Google Chat.

## 3. Imagens

O contexto de build precisa ser a **raiz do repositório**, porque os Dockerfiles copiam `shared/`:

```zsh
cd <raiz-do-repo-incident-pipeline>
for a in especialista handoff; do
  docker build -f agents/$a/Dockerfile -t localhost:32000/agent-$a:TAG . && \
  docker push localhost:32000/agent-$a:TAG
done
```

Troque `TAG` por um identificador novo a cada build (ex.: `origem-fix`). Com a tag
`latest` fixa, o pod novo pode reutilizar a imagem antiga.

## 4. Segredos e configuração

Todas as credenciais vão para o Secret do namespace `agent-system`. Desde o
B-18 (Helm único) o Secret é sempre `agent-secrets` (`existingSecret` do chart;
o kustomize, que anexava sufixo de hash, foi removido). O CLI continua com
`--secret auto` para compatibilidade. **Nunca cole a chave no chat nem em arquivo versionado.**
Use `read -s` e o CLI, que testa antes de gravar (ver
[incident-pipeline-cli.md](incident-pipeline-cli.md)):

```zsh
export IP_KUBECTL="microk8s kubectl"

# LLM: testa o endpoint e só grava se der HTTP 200
python3 scripts/incident_pipeline_cli.py set-llm \
  --model nvidia/nemotron-3-ultra-550b-a55b:free --restart

# Webhook do Google Chat: envia card de teste antes de gravar
python3 scripts/incident_pipeline_cli.py set-webhook \
  --canal google-chat --send-test --restart

# Token do ingest (Bearer). Gere um valor novo e não o imprima.
read -s 'INGEST_TOKEN?Token do ingest: '; echo
SECRET=$(microk8s kubectl -n agent-system get secret -o name | grep agent-secrets | head -1 | cut -d/ -f2)
microk8s kubectl -n agent-system patch secret "$SECRET" -p \
  "{\"data\":{\"ingest-auth-token\":\"$(printf '%s' "$INGEST_TOKEN" | base64 -w0)\"}}"
unset INGEST_TOKEN
```

No chart, os valores relevantes são:

| Chave | Valor usado na validação |
|---|---|
| `existingSecret` | `agent-secrets` |
| `ingest.enabled` | `true` |
| `agents.especialista.usarLlm` | `true` |
| `agents.especialista.modeloLlm` | `nvidia/nemotron-3-ultra-550b-a55b:free` |
| `agents.especialista.llmBaseUrl` | `https://openrouter.ai/api/v1` |
| `agents.handoff.canais` | `google_chat` |

## 5. Enviar um alerta

Use o IP do `agent-ingest` (clusterIP) ou um `port-forward` local. O endpoint exige
o Bearer quando `ingest-auth-token` está preenchido:

```zsh
SECRET=$(microk8s kubectl -n agent-system get secret -o name | grep agent-secrets | head -1 | cut -d/ -f2)
INGEST_AUTH_TOKEN=$(microk8s kubectl -n agent-system get secret "$SECRET" \
  -o jsonpath='{.data.ingest-auth-token}' | base64 -d)

curl -s -w "\nHTTP %{http_code}\n" -X POST "http://${INGEST_IP}:8081/alerts/alertmanager" \
  -H "Authorization: Bearer ${INGEST_AUTH_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"version":"4","status":"firing","alerts":[{"status":"firing",
       "labels":{"alertname":"TrinoWorkerDown","severity":"critical",
                 "namespace":"trino","pod":"trino-worker-0"},
       "annotations":{"summary":"Worker do Trino sem heartbeat há 5 min"},
       "startsAt":"2026-12-11T20:30:00Z"}]}'

unset INGEST_AUTH_TOKEN
```

Resposta esperada: `HTTP 202`. Com `401`, o token do cliente não bate com o do Secret.

O endpoint `/api/v2/alerts` do Alertmanager devolve `status` como objeto
(`{"state":"active"}`). O ingest normaliza isso para `firing`.

## 6. Verificação

Processo e restarts:

```zsh
microk8s kubectl -n agent-system get pods -o wide
```

Contadores (troque `IP` e `PORTA` pela saída de `get svc`/`get deploy`; a porta
de métricas do especialista é `8080`):

```zsh
curl -s "http://IP:8080/metrics" | grep '^agent_pipeline'
```

Esperado: `processed_total` sobe a cada alerta, `failures_total 0`, `retry_pending 0`.

Erros recentes em todos os agentes. Os logs ficam no host, em `/var/log/pods`:

```zsh
sudo sh -c 'grep -hEi "traceback|HandoffNaoEntregue|ERROR|Erro no LLM" \
  /var/log/pods/agent-system_*/*/*.log | tail -n 30'
```

Origem da análise. Sem a linha `Erro no LLM`, o modelo respondeu. O card também
mostra a origem (`LLM (<modelo>)` ou `fallback estático (KB)`).

Entrega. No log do handoff, procure `Mensagem Google Chat enviada` e
`Handoff: 1 sucesso, 0 erro`.

```zsh
sudo sh -c 'tail -n 20 /var/log/pods/agent-system_agent-handoff-*/*/*.log'
```

Pelo horário do container: os logs usam UTC. `20:30 UTC` aparece como `17:30 -03:00`.

## 7. Problemas encontrados e como resolver

| Sintoma | Causa | Ação |
|---|---|---|
| `HTTP 401` no ingest | Bearer ausente ou diferente do Secret | Recarregue o token com o bloco do §5; se persistir, `rollout restart deploy/agent-ingest` |
| `Erro no LLM: ... 403 ... Management key` | Chave de gerenciamento do OpenRouter, sem permissão de inferência | Crie uma chave de inferência em **Settings → Keys** (outra conta ou workspace se preciso) |
| `Erro no LLM: ... 429` | Cota do modelo `:free` esgotada | Aguarde ou troque o modelo com `set-llm --model ...` |
| Análise idêntica para alertas diferentes | Fallback estático (KB), sem LLM | Confira a origem no card e o log `Erro no LLM` |
| Pod novo em `ImagePullBackOff` | Imagem não existe no registry, ou pull do Docker Hub falhou | `rollout undo`, depois refazer o build com `docker pull python:3.11-slim` ou mirror (`mirror.gcr.io/library/python:3.11-slim` com `docker tag`) |
| `rollout status` travado com `1 old replicas pending termination` | ReplicaSet da imagem quebrada ainda existe | `kubectl delete pod` no pod em `ImagePullBackOff` |
| `x509: certificate is valid for <IP_ANTIGO> ... not <IP_NOVO>` | Certificado do kubelet com o IP antigo da LAN | `sudo microk8s refresh-certs --cert server.crt`; enquanto isso, use `clusterIP` e `/var/log/pods` |
| `read: -p: no coprocess` no zsh | `read -s -p` não existe no zsh | Use `read -s 'VAR?prompt: '` |
| Testes passam, mas não refletem o código | O venv `/tmp/ip-review` importa uma cópia antiga do pacote | Rode com `PYTHONPATH=$PWD/shared/src:$PWD/agents/<agente>/src` |
| `Modelo rejeitou response_format` no log | O modelo não suporta `json_object` | Não é erro: o especialista repete sem o parâmetro |

Rollback de um deploy ruim:

```zsh
microk8s kubectl -n agent-system rollout undo deploy/agent-especialista
microk8s kubectl -n agent-system rollout status deploy/agent-especialista --timeout=120s
```

## 8. Critério de aceite

- [ ] `HTTP 202` no disparo do alerta.
- [ ] `processed_total` incrementou e `failures_total` continua 0.
- [ ] Sem `Erro no LLM` para o alerta (análise via LLM).
- [ ] Card entregue, com `Origem da análise` preenchida.
- [ ] `Solução sugerida` e `Ações imediatas` separadas, sem placeholders (`<host>`) e sem nomes inventados.
