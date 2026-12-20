# incident-pipeline-cli

Script único, em Python stdlib, para configurar e validar o incident-pipeline
sem `kubectl patch` e `base64` na mão. Ele testa cada integração **antes** de
gravar no Secret e nunca imprime tokens nem URLs sensíveis.

```zsh
python3 scripts/incident_pipeline_cli.py --help
```

Não há dependência extra: o script roda com o Python 3.11+ do sistema.

## Opções globais

| Flag | Env | Default | Descrição |
|---|---|---|---|
| `--kubectl` | `IP_KUBECTL` | `kubectl` | Comando do kubectl, ex.: `"microk8s kubectl"` |
| `--namespace` | `IP_NAMESPACE` | `agent-system` | Namespace do pipeline |
| `--secret` | `IP_SECRET` | `auto` | Nome do Secret. `auto` resolve pelo que os Deployments referenciam (é `agent-secrets` desde o B-18; o sufixo de hash do kustomize não existe mais) |
| `--timeout` | | `15` | Timeout HTTP em segundos |

## Subcomandos

### `doctor`: preflight geral

Verifica, nesta ordem:

1. **Pods:** todos `Running` e `Ready` no namespace.
2. **Secret:** quais chaves conhecidas estão preenchidas, mostrando só o tamanho em bytes.
3. **LLM (com `--test-llm`):** testa a `openai-api-key` já gravada, sem exibir o valor.
4. **Fontes (com URLs):** Alertmanager, Loki e Ingest.

```zsh
export IP_KUBECTL="microk8s kubectl"
python3 scripts/incident_pipeline_cli.py doctor --test-llm \
  --alertmanager-url http://127.0.0.1:19093 \
  --ingest-url "http://${INGEST_IP}:8081"
```

Sai com `0` se tudo passar e com `1` se alguma checagem falhar.

### `set-llm`: grava a chave do LLM

1. Lê a chave de `LLM_API_KEY` ou pede oculta (`getpass`).
2. Testa `POST {base-url}/chat/completions` com um prompt de 10 tokens.
3. Só grava no Secret se o teste der `HTTP 200`.

| Flag | Descrição |
|---|---|
| `--base-url` | Default `https://openrouter.ai/api/v1` |
| `--model` | **Obrigatório.** Modelo usado no teste |
| `--key-name` | `openai-api-key` (default) ou `anthropic-api-key` |
| `--skip-test` | Grava sem testar. Use só com motivo |
| `--restart` | Reinicia `deploy/agent-especialista` após gravar |
| `--dry-run` | Mostra o que faria, sem alterar o cluster |

Diagnósticos do teste:

| Resultado | Significado |
|---|---|
| `HTTP 401` | Chave inválida ou revogada |
| `HTTP 403` com `Management key` | Chave de gerenciamento, sem permissão de inferência |
| `HTTP 429` | Cota esgotada ou rate limit do modelo |
| `erro de conexão` | Endpoint inacessível (DNS, rede, egress 443) |

### `set-webhook`: grava um canal de entrega

1. Lê a URL de `WEBHOOK_URL` ou pede oculta.
2. Valida o esquema: só `https://`, a menos que `--allow-http` seja usado (dev).
3. Com `--send-test`, envia uma mensagem de teste antes de gravar.
4. Grava na chave correspondente do Secret e, com `--restart`, reinicia `deploy/agent-handoff`.

| Canal | Chave no Secret |
|---|---|
| `google-chat` | `google-chat-webhook-url` |
| `slack` | `slack-webhook-url` |
| `teams` | `teams-webhook-url` |

```zsh
python3 scripts/incident_pipeline_cli.py set-webhook \
  --canal google-chat --send-test --restart
```

### `check-sources`: conectividade das fontes

| Fonte | Flag | Endpoint testado |
|---|---|---|
| Alertmanager | `--alertmanager-url` | `/api/v2/status` |
| Loki | `--loki-url` | `/ready` |
| Ingest | `--ingest-url` | `/health` |

```zsh
python3 scripts/incident_pipeline_cli.py check-sources \
  --alertmanager-url http://127.0.0.1:19093 \
  --loki-url http://127.0.0.1:3100
```

Sai com `2` se nenhuma fonte for informada.

## Segurança

- Chaves e URLs de webhook **não aparecem** na saída. O `doctor` mostra só o tamanho.
- Com `--dry-run`, o cluster não é alterado: a saída mostra `[dry-run] patch ...` no lugar do `kubectl`. O teste do endpoint continua sendo feito, porque é uma chamada de leitura.
- Cada gravação é um `kubectl patch` com o valor em base64 no próprio comando. O
  valor não entra em arquivo nem em histórico, desde que você use `getpass`, `read -s`
  ou `LLM_API_KEY`/`WEBHOOK_URL` definidos só na sessão.
- O script não cria recursos novos no cluster: só altera chaves do Secret existente
  e, opcionalmente, reinicia um deployment.

## Limitações

- O `--restart` reinicia nomes fixos (`agent-especialista` e `agent-handoff`). Se o
  chart usar outro nome de release, ajuste no código.
- Com GitOps (Argo CD), um `sync` pode sobrescrever o Secret. Para produção, gere o
  Secret com SealedSecrets em vez de `patch` direto.

## Testes

```zsh
python3 -m pytest tests/integration/test_cli.py -q
```

Os testes cobrem: classificação 403/200 do LLM, `--dry-run` sem vazamento de chave,
bloqueio de HTTP inseguro e `check-sources`.
