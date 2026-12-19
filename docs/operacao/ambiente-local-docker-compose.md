# Ambiente local (docker compose)

Caminho para qualquer pessoa rodar o pipeline completo na própria máquina,
sem cluster e **sem nenhuma credencial**. É o ambiente de demonstração.

## Três comandos

```bash
make up      # pipeline: ingest + 4 agentes
make demo    # pipeline + colheita local, já envia um incidente
make up-obs  # pipeline + Prometheus/Grafana/Loki
```

Não há passo de configuração: o `make up` cria `data/` e copia `.env.example`
para `.env` (tudo vazio) na primeira execução.

## O que sobe

| Serviço | Porta no host | O que é |
|---|---|---|
| `ingest` | 8081 | `POST /ingest` e `/alerts/alertmanager` — a porta de entrada |
| `redator` | — | sanitiza (redação de senha/token/JWT/chaves) |
| `triador` | — | classifica domínio/severidade/ambiguidade |
| `especialista` | — | causa raiz e solução (KB estática ou LLM) |
| `handoff` | 8080 | entrega nos canais |
| `sink` | 8099 | colheita local das entregas (`make demo`) |
| `prometheus` | 9090 | perfil `obs` |
| `grafana` | 3000 | perfil `obs`, admin/admin |
| `loki` | 3100 | perfil `obs` |

Todos compartilham `./data` com o mesmo layout do cluster: `/data/in`,
`/data/out`, `/data/.state`.

## Enviar um incidente

```bash
make incident MSG='ERROR - senha=x token=y\nDAG etl_clientes task load failed'

# ou direto na API (útil para script)
curl -s -X POST http://127.0.0.1:8081/ingest \
  -H 'Content-Type: text/plain' --data-binary @alerta.txt

# webhook do Alertmanager
curl -s -X POST http://127.0.0.1:8081/alerts/alertmanager \
  -H 'Content-Type: application/json' -d @payload-alertmanager.json
```

Em ~10s os artefatos aparecem em `data/out/`:

```
bruto_*.txt                     entrada crua (não fica aí: vai para data/in)
bruto_*_limpo.txt               sanitizado
bruto_*.record.json             record correlacionado (sem conteúdo bruto)
bruto_*_limpo.classificacao.json
bruto_*_limpo.classificacao.analise.json
bruto_*_limpo.classificacao.handoff.json
```

## Canais de entrega (Google Chat e Discord)

O padrão funciona sem conta: as URLs dos canais apontam para o `sink`, que
aceita o payload e grava em `data/out/entregas/`. `make up` entrega em um canal;
`make demo` entrega nos dois (`google_chat,discord`).

```bash
make entregas          # lista o que o sink recebeu
make ultima-entrega    # mostra a última entrega (JSON legível)
```

Para entregar de verdade, preencha no `.env` e suba de novo:

```bash
# Google Chat: Apps e integrações -> Webhooks na sala
GOOGLE_CHAT_WEBHOOK_URL=https://chat.googleapis.com/v1/spaces/...&token=...

# Discord: Server Settings -> Integrations -> Webhooks
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/<id>/<token>
```

As duas variáveis aceitam webhook real ou o sink, sem reiniciar nada além de
`make demo`. Um canal sem URL nunca quebra o outro: o Handoff só considera
falha quando **nenhum** canal entregou.

> Discord responde **204** em sucesso (o Google Chat responde 200). O código
> trata os dois; se você vir "HTTP 204" como erro em algum lugar, é bug.

## LLM (opcional)

Sem chave, o Especialista usa a base de conhecimento estática — o pipeline
funciona igual, só a análise é menos específica.

Para usar um modelo local (Ollama, vLLM, LiteLLM):

```bash
# .env
USAR_LLM=true
MODELO_LLM=llama3.1
LLM_BASE_URL=http://host.docker.internal:11434/v1
```

`host.docker.internal` (não `localhost`) porque dentro do container o
`localhost` é o próprio container. No Linux, adicione ao serviço do
`especialista` em `docker-compose.yml`:

```yaml
extra_hosts:
  - "host.docker.internal:host-gateway"
```

## Hot reload

O código é montado do host (`./agents`, `./shared`) e as dependências vêm do
venv da imagem. Editar um watcher e `docker compose restart redator` já usa o
arquivo novo — sem rebuild. Só mudança de **dependência** exige rebuild:

```bash
docker compose build redator
```

## Observabilidade

```bash
make up-obs
```

- Prometheus: <http://127.0.0.1:9090> — targets `agent-*` em `up`.
- Grafana: <http://127.0.0.1:3000> — dashboard **Agent Pipeline Overview**.

O Prometheus local usa scrape estático (`monitoring/prometheus.local.yml`) por
nome de serviço. O `monitoring/prometheus.yml` é o do cluster, com
`kubernetes_sd_configs`, e não funciona fora do k8s.

O dashboard mostra só métricas que existem de fato no `/metrics`:
`agent_pipeline_processed_total`, `agent_pipeline_failures_total`,
`agent_pipeline_retry_pending`, `agent_pipeline_known_files` e
`agent_uptime_seconds`.

## Operação

```bash
make ps               # estado dos serviços
make logs             # logs de tudo (segue)
docker compose logs -f redator
make down             # derruba, mantém ./data
make clean-local      # derruba e apaga ./data e os volumes
```

## Solução de problemas

| Sintoma | Causa / correção |
|---|---|
| `make incident` falha com 401 | `INGEST_AUTH_TOKEN` preenchido no `.env`; use `make incident` (lê o token) ou passe o `Authorization: Bearer` |
| `make incident` falha com 429 | rate limit do ingest: no compose dev ele está **desligado** (`INGEST_RATE_MAX=0`); se você o ligou no `.env`, espere a janela ou aumente o limite (fora de local o default é 120 req/60 s por IP — B-29) |
| Handoff "nenhum canal entregou", erro `Failed to resolve 'sink'` | o serviço `sink` não subiu: `make demo`, ou `make up` (o sink sobe em ambos) |
| Entrega ilegível (`Permission denied`) em `data/out/entregas` | o sink grava com o UID do host; rode `make demo` de novo (o `export LOCAL_UID` do Makefile já faz isso) |
| Incidente não anda em ~15s | é o tempo de settle+varredura (2s por ciclo, 10s de settle). Veja `make logs` |
| `pull access denied` no `make up-obs` | as tags das imagens de observabilidade precisam existir no Docker Hub; estão fixas em `prom/prometheus:v2.53.5`, `grafana/loki:2.9.17`, `grafana/grafana:13.2.8` |
| Porta ocupada (8080/8081/9090/3000) | a 8080 do host é o handoff; 8081 é o ingest; ajuste em `docker-compose.yml` se necessário |

## Diferença em relação ao cluster

| | Local (compose) | Cluster (k8s) |
|---|---|---|
| Credencial | nenhuma obrigatória | Secret (webhook/LLM) |
| Entrega default | sink local | canal real ou backoff |
| Observabilidade | scrape estático | `kubernetes_sd` + anotações nos pods |
| Namespace | não se aplica | `agent-system` |
