# Como retomar depois do desligamento

Estado em 2026-12-20: **v1.0.0** (tag `v1.0.0`). Cluster no ar, 5 pods
Running (`agent-ingest` incluso) em `agent-system`, com webhook do Discord e
LLM configurados. Escopo da versão em
[docs/release-v1.0.0.md](../docs/release-v1.0.0.md).

> ⚠️ **Não suba o `docker.service` nesta máquina.** A instrução antiga deste
> documento ("suba o Docker primeiro") causou o incidente do `:80` documentado
> em `~/workz/iamcflb/infra/docs/memoria/MEM-0017` — o Docker reescreve o
> iptables e apaga o DNAT do ingress. O registry em uso é
> `localhost:32000` (addon `registry` do microk8s), que não depende do Docker.
> O microk8s é snap e sobe sozinho: `microk8s status --wait-ready`.

> As imagens no registry local são `localhost:32000/agent-*:dev` (tag mutável,
> `imagePullPolicy: Always`), construídas a partir da `main`. Depois de religar,
> confira se os pods puxaram o código atual (§1.1).

Memória completa da sessão:

```bash
python3 ~/.ori/global/features/memoria-sessao/memoria_sessao.py usar incident-pipeline
```

---

## 1. Religar os serviços

```bash
# microk8s é snap e sobe sozinho:
microk8s status --wait-ready

microk8s kubectl get nodes
microk8s kubectl -n agent-system get pods
```

Esperado: nó `zoio` Ready e 5 pods `1/1 Running`
(`agent-redator`, `agent-triador`, `agent-especialista`, `agent-handoff`,
`agent-ingest`). Se `agent-ingest` não existir, o cluster está com o
manifest antigo: `make deploy-dev` (§1.1).

Se o `:80` do host não responder (`curl -o /dev/null -w '%{http_code}'
http://127.0.0.1:80/` → `000`), leia
`~/workz/iamcflb/infra/docs/memoria/MEM-0020` (portmap órfão) — **não** suba o
Docker achando que resolve; é o oposto.

### Se algum pod ficar em `ErrImagePull` / `ImagePullBackOff`

**Causa real (reboot de 11→14/dez, já corrigida):** o Docker estava `disabled`,
o registry era `localhost:5000` (não existe) e todos os pods ficaram em
`ImagePullBackOff`. Hoje:

- o registry é o addon `registry` do microk8s, em **`localhost:32000`**
  (NodePort) — não depende do Docker;
- o build local é **podman** (build de usuário, sem daemon):
  `podman build ...` + `podman push localhost:32000/...`. Docker fica parado.

Sequência de recuperação:

```bash
# 1. O registry é um pod do microk8s; confirme
curl -s http://localhost:32000/v2/_catalog

# 2. Forçe o pull nos pods parados
microk8s kubectl -n agent-system rollout restart deploy

# 3. Aguarde o rollout
microk8s kubectl -n agent-system rollout status deploy/agent-redator --timeout=180s
```

Se `/_catalog` vier vazio, o volume do registry se perdeu: republique as
imagens com o bloco abaixo.

Se o registry foi perdido (disco limpo), republique as imagens:

```bash
# contexto de build é a RAIZ (Dockerfiles fazem COPY shared)
for a in redator triador especialista handoff; do
  podman build -f agents/$a/Dockerfile -t localhost:32000/agent-$a:dev .
  podman push localhost:32000/agent-$a:dev --tls-verify=false
done
microk8s kubectl -n agent-system rollout restart deploy
```

Registre a seção §1.1 na memória: as imagens no registry podem ser anteriores
ao código, e `/metrics` respondendo 404 em um pod é o sintoma disso.

> O pod só puxa imagem nova quando o rollout reinicia. `imagePullPolicy` é
> `Always` em dev, mas o pull acontece na criação do pod.

### 1.1 Republicar as imagens com o código da v1.0.0

As imagens no registry podem ser anteriores ao release (`/metrics` respondendo
404 dentro do pod é o sintoma). Para alinhar o cluster ao código:

```bash
cd /home/cflb/workz/iamcflb/ideias-perigosas/incident-pipeline
for a in redator triador especialista handoff; do
  podman build -f agents/$a/Dockerfile -t localhost:32000/agent-$a:dev .
  podman push localhost:32000/agent-$a:dev --tls-verify=false
done
microk8s kubectl -n agent-system rollout restart deploy

# Confirme: /metrics deve responder 200 agora
microk8s kubectl -n agent-system exec deploy/agent-triador -c triador -- \
  python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/metrics',timeout=3).status)"
```

Se `agent-ingest` ainda não existir no cluster, aplique o chart:

```bash
make deploy-dev    # helm upgrade --install ... -f charts/incident-pipeline/values-dev.yaml
```

## 2. Confirmar a entrega (webhook e LLM)

> **Este bloco descreve o ambiente de 14/dez (Secret vazio, Google Chat).** No
> estado atual (v1.0.0) o Secret já está preenchido: Discord
> (`discord-webhook-url`) e OpenRouter (`openai-api-key`), com o modelo no
> ConfigMap `pipeline-settings`. Use os mesmos comandos trocando o canal.

O handoff fica em backoff **de propósito** enquanto nenhum canal entrega: ele não
marca o incidente como processado e retenta.

```bash
# O CLI testa a URL antes de gravar. Não é preciso montar base64 na mão.
export IP_KUBECTL="microk8s kubectl"
python3 scripts/incident_pipeline_cli.py set-webhook \
  --canal google-chat --send-test --restart
```

Ele lê a URL de `WEBHOOK_URL` ou pede oculta, envia um card de teste e só grava
no Secret se o canal responder 2xx. Se preferir o comando manual:

```bash
# 1. O Secret é sempre `agent-secrets` (existingSecret do chart)
SECRET=$(microk8s kubectl -n agent-system get deploy agent-handoff \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="GOOGLE_CHAT_WEBHOOK_URL")].valueFrom.secretKeyRef.name}')

# 2. Aplique a URL (crie o webhook em Apps e integrações -> Webhooks na sala)
microk8s kubectl -n agent-system patch secret "$SECRET" \
  -p "{\"data\":{\"google-chat-webhook-url\":\"$(printf '%s' 'COLE_A_URL_AQUI' | base64 -w0)\"}}"

# 3. Reinicie para carregar a env
microk8s kubectl -n agent-system rollout restart deploy/agent-handoff
```

Os incidentes que estavam em backoff são entregues automaticamente.

> **O secret não é recriado por deploy.** Desde o B-18 (Helm único) o
> chart recebe `existingSecret` (`agent-secrets`) e nunca cria `kind: Secret`;
> `helm upgrade` não apaga nem zera credenciais. O sufixo de hash do kustomize
> não existe mais.

### O `kubectl apply` que caía no cluster ERRADO (resolvido)

Durante o desligamento, um `git push` emitiu erros de `kubectl apply` no
stderr **sem ter sido chamado pelo comando**. A mensagem era
`spec.selector: field is immutable`.

**Causa encontrada em 14/dez:** o `kubectl` do PATH aponta para
`k3d-theseed-k8s` (contexto `geoflow`, de **outro projeto**), e esse cluster
tem um namespace `agent-system` **próprio**, com deployments de 40 dias e
manifesto antigo. Todo `apply` deste repo caía lá. Não era fantasma: era o
alvo errado.

Confirme sempre antes de aplicar:

```bash
microk8s kubectl config current-context   # deve ser: microk8s
kubectl config current-context           # NÃO use este: k3d-theseed-k8s
```

O Makefile agora usa `KUBECTL ?= microk8s kubectl` e tem o alvo
`checar-contexto`, que aborta se o contexto não for `microk8s`. Ele roda antes
de `deploy-dev`, `deploy-prod`, `diff-*`, `undeploy-*` e do padrão `deploy-%`.
Para aplicar em outro cluster de propósito, passe `KUBECTL_CONTEXT=` vazio.

O cluster ficou íntegro (4 pods Running, selectors corretos), mas o incidente
**zerou o secret** — como o webhook já estava vazio, não houve perda. Se isso
acontecer de novo com valor configurado, o handoff volta ao backoff. Confira
depois de qualquer `push`:

```bash
microk8s kubectl -n agent-system exec deploy/agent-handoff -c handoff -- \
  sh -c 'echo "${GOOGLE_CHAT_WEBHOOK_URL:-VAZIO}"'
```

Se aparecer `VAZIO`, reaplique a URL (§2).

## 3. Verificar que está tudo bem

```bash
cd /home/cflb/workz/iamcflb/ideias-perigosas/incident-pipeline
make test-fast      # 335 testes, ~3min
make lint && make typecheck
make e2e            # 4 watchers + ingest, exige entrega real no webhook

# Pipeline de verdade no cluster — pela porta de entrada HTTP
microk8s kubectl -n agent-system port-forward svc/agent-ingest 8081:8081 &
curl -s -X POST http://127.0.0.1:8081/ingest \
  -H 'Content-Type: text/plain' \
  --data-binary $'ERROR - senha=x token=y\nDAG etl_clientes task load failed\nScheduler heartbeat missed\n'

# Alternativa: escrever direto no PVC (sem depender do ingest)
microk8s kubectl -n agent-system exec deploy/agent-redator -c redator -- \
  bash -c 'cat > /data/in/bruto_retomada.txt' <<'EOF'
ERROR - senha=x token=y
DAG etl_clientes task load failed
Scheduler heartbeat missed
EOF
```

Depois de ~10s, `/data/out/` deve ter os 5 artefatos e o webhook deve ter
recebido a mensagem. Se o webhook estiver vazio, o handoff retenta em backoff
(sem perder o incidente) — configure a URL em §2.

## 4. Pendências (não bloqueiam uso)

Detalhe em [../docs/backlog.md](../docs/backlog.md) e no escopo declarado do
release em [../CHANGELOG.md](../CHANGELOG.md).

Estado deste ambiente (v1.0.0 — 2026-12-20):

- **Secret preenchido.** Discord e OpenRouter configurados no `agent-secrets`
  (`discord-webhook-url`, `openai-api-key`); o modelo vem do ConfigMap
  `pipeline-settings` (`incident-pipeline-cli set-llm`). `doctor` confere.
- **O cluster roda imagens locais.** `localhost:32000/agent-*:dev` (tag mutável,
  `imagePullPolicy: Always`) — buildadas na máquina e empurradas pelo addon
  `registry` do microk8s. Pacotes do GHCR são privados; para usá-los no cluster é
  preciso `imagePullSecret`.
- **Deploy é Helm, caminho único** (B-18). Em dev:
  `make deploy-dev` → `helm upgrade --install ... -f charts/incident-pipeline/values-dev.yaml`.
  O `kustomize` (`k8s/`) não existe mais.
- **CI não implanta.** Os jobs `deploy-dev`/`deploy-hml`/`deploy-prod` ficam
  **verdes mas são pulados** sem `KUBECONFIG_DEV`/`KUBECONFIG_HML`/`KUBECONFIG_PROD`
  nos secrets do repositório. Push no `main` **não** atualiza o cluster.
- **Tag `v1.0.0` publicada** (20/dez): imagens
  `ghcr.io/iamcflb/incident-pipeline/agent-*:1.0.0`, `:v1.0.0` e `:production`.
  O beta.1 (14/dez) continua existindo como tag.
- **Landing no Pages**: o workflow `pages.yml` falha com 403 até ativar
  Settings → Pages → Source: GitHub Actions.
- **Abertos na v1.0.0:** B-12 (cobertura 58–74% → 80%, P1), B-13 (logs do pod),
  B-17 (config centralizada), B-20 (`doctor` no cluster) e B-30..B-34
  (segurança). Ver [docs/release-v1.0.0.md](../docs/release-v1.0.0.md).
