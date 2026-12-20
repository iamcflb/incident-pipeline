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
# ATENÇÃO: o Docker está `disabled` e NÃO sobe no boot. Sem ele o registry
# localhost:5000 não existe e os 4 pods ficam em ImagePullBackOff (observado
# no reboot de 11→14/dez). Suba o Docker primeiro:
sudo systemctl start docker

# microk8s é snap e sobe sozinho — mas cai se o Docker estava fora, então
# garanta que está de pé:
sudo microk8s start
microk8s status --wait-ready

microk8s kubectl get nodes
microk8s kubectl -n agent-system get pods
```

Esperado: nó `zoio` Ready e 5 pods `1/1 Running`
(`agent-redator`, `agent-triador`, `agent-especialista`, `agent-handoff`,
`agent-ingest`). Se `agent-ingest` não existir, o cluster está com o
manifest antigo: `make deploy-dev` (§1.1).

### Se algum pod ficar em `ErrImagePull` / `ImagePullBackOff`

**Causa real observada no reboot de 11→14/dez:** o serviço `docker` está
`disabled` (não sobe no boot), então o registry `localhost:5000` não existe e
todos os pods ficam em `ImagePullBackOff`. Sequência completa de recuperação:

```bash
# 1. Docker (está disabled: precisa de start manual)
sudo systemctl start docker
docker ps --filter name=incident-registry   # sobe sozinho pelo restart policy

# 2. O microk8s cai quando o Docker estava fora — reinicie
sudo microk8s start
microk8s status --wait-ready

# 3. Confirme que as imagens sobreviveram (ficam no volume do registry)
curl -s http://localhost:5000/v2/_catalog

# 4. Force o pull nos pods parados
microk8s kubectl -n agent-system rollout restart deploy
```

Se `/_catalog` vier vazio, o volume do registry se perdeu: republique as
imagens com o bloco abaixo.

Para não repetir o problema:
```bash
sudo systemctl enable docker   # sobe junto com a máquina
```

Se o registry foi perdido (disco limpo), republique as imagens:

```bash
# docker-build usa contexto na raiz e tag $(REGISTRY)/agent-<x>:$(TAG).
make docker-build REGISTRY=localhost:5000 TAG=dev
docker push localhost:5000/agent-redator:dev
docker push localhost:5000/agent-triador:dev
docker push localhost:5000/agent-especialista:dev
docker push localhost:5000/agent-handoff:dev
microk8s kubectl -n agent-system rollout restart deploy
```

Registre a seção §1.1 na memória: as imagens no registry podem ser anteriores
ao código, e `/metrics` respondendo 404 em um pod é o sintoma disso.

> O pod só puxa imagem nova quando o rollout reinicia. `imagePullPolicy` é
> `Always` em dev, mas o pull acontece na criação do pod.

### 1.1 Republicar as imagens com o código do beta

As imagens no registry podem ser anteriores ao release (`/metrics` respondendo
404 dentro do pod é o sintoma). Para alinhar o cluster ao código:

```bash
cd /home/cflb/workz/iamcflb/ideias-perigosas/incident-pipeline
make docker-build REGISTRY=localhost:5000 TAG=dev
make docker-push   REGISTRY=localhost:5000 TAG=dev
microk8s kubectl -n agent-system rollout restart deploy

# Confirme: /metrics deve responder 200 agora
microk8s kubectl -n agent-system exec deploy/agent-triador -c triador -- \
  python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/metrics',timeout=3).status)"
```

Se `agent-ingest` ainda não existir no cluster, aplique o manifest novo:

```bash
make deploy-dev    # helm upgrade --install ... -f charts/incident-pipeline/values-dev.yaml
```

## 2. Desbloquear a entrega (o único item pendente)

O handoff está em backoff **de propósito**: nenhum canal entregou, então ele não
marca o incidente como processado e retenta.

```bash
# O CLI descobre o nome real do secret (sufixo do kustomize) sozinho e testa a
# URL antes de gravar. Não é preciso montar base64 na mão.
export IP_KUBECTL="microk8s kubectl"
python3 scripts/incident_pipeline_cli.py set-webhook \
  --canal google-chat --send-test --restart
```

Ele lê a URL de `WEBHOOK_URL` ou pede oculta, envia um card de teste e só grava
no Secret se o canal responder 2xx. Se preferir o comando manual:

```bash
# 1. Descubra o nome real do secret (tem sufixo do kustomize)
SECRET=$(microk8s kubectl -n agent-system get deploy agent-handoff \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="GOOGLE_CHAT_WEBHOOK_URL")].valueFrom.secretKeyRef.name}')

# 2. Aplique a URL (crie o webhook em Apps e integrações -> Webhooks na sala)
microk8s kubectl -n agent-system patch secret "$SECRET" \
  -p "{\"data\":{\"google-chat-webhook-url\":\"$(printf '%s' 'COLE_A_URL_AQUI' | base64 -w0)\"}}"

# 3. Reinicie para carregar a env
microk8s kubectl -n agent-system rollout restart deploy/agent-handoff
```

Os incidentes que estavam em backoff são entregues automaticamente.

> **O secret não é mais recriado por deploy.** Desde o B-18 (Helm único) o
> chart recebe `existingSecret` e nunca cria `kind: Secret`; `helm upgrade` não
> apaga nem zera credenciais. O aviso antigo sobre `apply -k` regenerar o
> secret vazio deixou de valer quando o kustomize foi removido.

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

Estado deste ambiente:

- **Secret vazio.** É o único bloqueio real: sem webhook/LLM configurado, o
  handoff fica em backoff e o especialista usa o fallback estático (§2 e
  `incident_pipeline_cli.py set-llm`).
- **CI não implanta.** Os jobs `deploy-dev` e `deploy-prod` aparecem **verdes
  mas são pulados**: sem `KUBECONFIG_DEV`/`KUBECONFIG_PROD` nos secrets do
  repositório, os passos `Set up kubectl`, `Deploy` e `Wait for rollout` são
  skipped. Push no `main` **não** atualiza o cluster; a implantação é manual:
  `make docker-build && make docker-push && make deploy-dev` (§1.1).
- **Pacotes do GHCR são privados.** O push funciona, mas o cluster só puxa de
  `localhost:5000`. Para usar GHCR, crie um `imagePullSecret`.
- **Tag `v1.0.0-beta.1` publicada** (14/dez), com imagens
  `ghcr.io/iamcflb/incident-pipeline/agent-*:1.0.0-beta.1` e
  `:v1.0.0-beta.1`. O cluster roda o mesmo código (só o CI mudou depois do
  deploy).
- **Candidatos da v1.0.0:** B-12 (cobertura 50–73% → 80%), B-14 (política de
  dados para LLM externo), B-15 (timeout do cliente LLM), B-18 (um único
  caminho de deploy) e B-19 (ServiceMonitor + smoke de scrape).
