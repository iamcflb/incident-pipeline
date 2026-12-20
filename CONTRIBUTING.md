# Como contribuir

Obrigado pelo interesse. Este projeto processa logs de incidentes — inclusive
logs que **contêm credenciais** — então algumas regras aqui não são estilo, são
segurança.

## Antes de abrir um PR

```bash
make test-fast      # 335 testes, ~3min
make lint           # ruff (por pacote + tests/integration + scripts)
make typecheck      # mypy (roda por pacote)
make e2e            # ingest HTTP -> 4 watchers -> entrega real no webhook
```

`make ci` roda os quatro em sequência — é o mesmo que o CI faz.

Rode o lint **depois** de criar arquivos de teste: é erro comum validar antes
e o CI reprovar (já aconteceu com `RUF015`).

### Ambiente local

Não é preciso cluster nem credencial:

```bash
make up      # pipeline completo (ingest + 4 agentes)
make demo    # sobe + envia incidente + colhe entrega local
```

Detalhes em [docs/operacao/ambiente-local-docker-compose.md](docs/operacao/ambiente-local-docker-compose.md).

### Deploy e imagens

Uma imagem por ambiente, e o nome da imagem diz qual é:

| Origem | Imagem | Values (Helm) | Secret |
|---|---|---|---|
| branch `main` | `demo` | `charts/incident-pipeline/values.yaml` | `KUBECONFIG_HML` |
| branch `dev` | `dev-<sha7>` | `charts/incident-pipeline/values-dev.yaml` | `KUBECONFIG_DEV` |
| tag `v*` estável | `<versão>` + `production` | `charts/incident-pipeline/values-prod.yaml` | `KUBECONFIG_PROD` |

O chart Helm é o **único caminho de deploy** (B-18): o kustomize foi removido
para não divergir em silêncio.

**Antes de aplicar no cluster**, confira o contexto — `kubectl` do PATH pode
apontar para outro cluster que também tem `agent-system`:

```bash
microk8s kubectl config current-context   # deve ser: microk8s
make deploy-dev                           # aborta se o contexto estiver errado
```

### Testes de contrato

Além dos testes de código, `tests/integration/test_ci_contrato.py` e
`test_manifests_codigo.py` travam invariantes que já quebraram:

- toda env lida por `os.getenv` no watcher precisa existir no manifest;
- branch → overlay → secret → imagem do CI;
- `environment` do deploy tem que ser estático (dinâmico não é suportado).

## Regras que valem revisão

1. **Nunca** comite um log bruto real, um `.record.json` real ou um payload de
   handoff real. Eles podem conter nome de host interno, IP de pod, e-mail de
   usuário e, no caso do bruto, o segredo que o Redator ia remover.
   Use dados sintéticos nos testes.
2. **Nunca** comite webhook, token ou kubeconfig. Os manifests k8s usam
   `secretGenerator` com valores vazios por design.
3. O `record.json` **não** carrega o conteúdo bruto (`BrutoInput.conteudo` é
   `None`, com `metadata["bruto_ref"]`). Se você encontrar um caminho que
   grave o bruto ali, é um bug — abra issue.
4. Toda escrita em arquivo que outro agente vai ler passa por
   `salvar_json`/`os.replace`, nunca `open(path, "w")` direto.

## Contrato entre agentes

O contrato é `shared/src/agent_shared/schemas.py` (Pydantic). Mudar um campo
ali é mudança de contrato entre quatro serviços: precisa de nota de migração,
porque o PVC pode conter artefatos no formato antigo.

## Commits

Mensagem no imperativo, dizendo **o que quebrava** e **por que a correção
resolve**. Se puder, inclua a evidência (saída de teste, medição).

## Licença das contribuições

Ao enviar um PR você concorda em licenciar sua contribuição sob a
[Apache License 2.0](LICENSE), conforme a seção 5 da licença.
