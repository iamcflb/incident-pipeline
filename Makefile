# Makefile for Agent Architecture

.PHONY: help install test test-fast e2e lint typecheck format build docker-build docker-push deploy-dev deploy-prod clean adr ci up demo up-obs down logs ps incident entregas ultima-entrega clean-local checar-contexto

# Default target
help:
	@echo "Agent Architecture - Micro-agentes para Classificação de Incidentes"
	@echo ""
	@echo "Targets:"
	@echo "  install       - Instala dependências de todos os agentes"
	@echo "  test          - Roda todos os testes"
	@echo "  test-<agent>  - Roda testes de um agente específico (redator, triador, especialista, handoff)"
	@echo "  lint          - Roda ruff em todo o código"
	@echo "  typecheck     - Roda mypy em todo o código"
	@echo "  build         - Build local de todas as imagens Docker"
	@echo "  docker-build  - Build multi-arch para registry"
	@echo "  docker-push   - Push para registry"
	@echo "  deploy-dev    - Deploy no cluster dev (microk8s)"
	@echo "  deploy-prod   - Deploy no cluster prod (exige KUBECONFIG)"
	@echo ""
	@echo "Local (docker compose, sem cluster e sem credencial):"
	@echo "  up            - Sobe pipeline completo (ingest + 4 agentes)"
	@echo "  demo          - Sobe + envia incidente e colhe entrega local"
	@echo "  up-obs        - Sobe também Prometheus/Grafana/Loki"
	@echo "  incident      - Envia incidente: make incident MSG='...'"
	@echo "  entregas      - Lista entregas locais (sink)"
	@echo "  logs / ps / down / clean-local"
	@echo ""
	@echo "  clean         - Remove artefatos de build"
	@echo "  adr           - Lista ADRs"

# ===================== Environment =====================
# Testes e execução local não dependem de `pip install -e .`: basta o PYTHONPATH.
# (Os .pth de instalções antigas podem apontar para um caminho que já não existe.)
ROOT := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
PYTHONPATH := $(ROOT)shared/src:$(ROOT)agents/redator/src:$(ROOT)agents/triador/src:$(ROOT)agents/especialista/src:$(ROOT)agents/handoff/src
export PYTHONPATH
PYTHON ?= python3
# O cluster é microk8s. O `kubectl` do PATH pode apontar para OUTRO cluster —
# nesta máquina ele aponta para k3d-theseed-k8s (contexto `geoflow`), que tem um
# namespace `agent-system` de outro projeto. `make deploy-dev` foi aplicado lá
# por engano, criando agent-ingest e NetworkPolicies no cluster alheio.
#
# Default: `microk8s kubectl`, que é o cluster deste projeto. Para usar outro,
# passe KUBECTL explicitamente (e confira o contexto ANTES):
#   KUBECTL="kubectl --context k3d-theseed-k8s" make deploy-dev
KUBECTL ?= microk8s kubectl
HELM ?= microk8s helm
NAMESPACE ?= agent-system

# Recusa aplicar se o contexto atual não for o esperado. Roda antes de qualquer
# apply/delete; `make deploy-dev KUBECTL=...` continua funcionando com
# KUBECTL_CONTEXT vazio.
KUBECTL_CONTEXT ?= microk8s

checar-contexto:
	@atual=$$($(KUBECTL) config current-context 2>/dev/null || echo '?'); \
	if [ -n "$(KUBECTL_CONTEXT)" ] && [ "$$atual" != "$(KUBECTL_CONTEXT)" ]; then \
		echo "ERRO: contexto atual é '$$atual', esperado '$(KUBECTL_CONTEXT)'."; \
		echo "      Aplicar aqui atingiria o cluster errado. Confira com:"; \
		echo "        $(KUBECTL) config current-context"; \
		echo "      Para aplicar mesmo assim: make <alvo> KUBECTL_CONTEXT="; \
		exit 1; \
	fi

# Registry e tag das imagens de dev. O addon `registry` do microk8s escuta em
# localhost:32000 (NodePort); o overlay dev aponta para lá. O 5000 era o default
# histórico e NÃO existe neste cluster — `docker push localhost:5000/...`.
REGISTRY ?= localhost:32000
TAG ?= dev

# ===================== Installation =====================
install:
	@echo "Installing shared library..."
	cd shared && pip install -e ".[dev]"
	@echo "Installing redator..."
	cd agents/redator && pip install -e ".[dev]" --no-deps
	@echo "Installing triador..."
	cd agents/triador && pip install -e ".[dev]" --no-deps
	@echo "Installing especialista..."
	cd agents/especialista && pip install -e ".[dev]" --no-deps
	@echo "Installing handoff..."
	cd agents/handoff && pip install -e ".[dev]" --no-deps

# ===================== Testing =====================
test: test-shared test-redator test-triador test-especialista test-handoff test-integration

test-shared:
	cd shared && $(PYTHON) -m pytest tests -v --cov=agent_shared

test-redator:
	cd agents/redator && $(PYTHON) -m pytest tests -v --cov=redator

test-triador:
	cd agents/triador && $(PYTHON) -m pytest tests -v --cov=triador

test-especialista:
	cd agents/especialista && $(PYTHON) -m pytest tests -v --cov=especialista

test-handoff:
	cd agents/handoff && $(PYTHON) -m pytest tests -v --cov=handoff

# Testes que atravessam pacotes (redator + handoff + shared). Ficam fora de
# shared/tests para que aquele pacote continue testável com só a lib instalada.
test-integration:
	$(PYTHON) -m pytest tests/integration -v

# Verificação de integração dos 4 watchers em processos separados.
e2e:
	$(PYTHON) scripts/verify_watchers_e2e.py

# Só unitários, rápido e sem cobertura (útil em loop de desenvolvimento).
test-fast:
	$(PYTHON) -m pytest shared/tests agents/*/tests tests/integration -q -p no:warnings

# ===================== Linting & Type Checking =====================
# Roda POR PACOTE, igual ao CI. Da raiz o ruff não lê o ruff.toml de cada
# pacote, então `make lint` passava enquanto o CI (ruff check src tests dentro
# do pacote) falhava — foi assim que imports sobrando chegaram ao main.
lint:
	cd shared && ruff check src tests
	cd agents/redator && ruff check src tests
	cd agents/triador && ruff check src tests
	cd agents/especialista && ruff check src tests
	cd agents/handoff && ruff check src tests
	$(PYTHON) -m ruff check tests/integration scripts

# Roda mypy por pacote: a partir da raiz o mypy não enxerga o
# [tool.mypy] de cada pyproject.toml, e aí a config não se aplica.
typecheck:
	cd shared && mypy src
	cd agents/redator && mypy src
	cd agents/triador && mypy src
	cd agents/especialista && mypy src
	cd agents/handoff && mypy src

format:
	ruff check --fix shared/src agents/*/src agents/*/tests
	ruff format shared/src agents/*/src agents/*/tests

# ===================== Docker =====================
# Contexto na RAIZ: os Dockerfiles fazem `COPY shared ./shared/` (a lib comum
# fica fora de agents/<x>). Com context ./agents/<x> o build falha em
# "COPY shared: not found" — o mesmo bug que o CI já tinha e corrigiu.
#
# `--load` carrega a imagem no Docker local; multi-arch com `--load` não é
# suportado, então o default é a arquitetura do host. Para publicar multi-arch,
# use `make docker-build PLATFORMS=linux/amd64,linux/arm64` com --push.
PLATFORMS ?= local
BUILDX_FLAGS = $(if $(filter local,$(PLATFORMS)),--load,--platform $(PLATFORMS))

docker-build:
	@for a in redator triador especialista handoff; do \
		echo "==> agent-$$a"; \
		docker buildx build $(BUILDX_FLAGS) \
			-f agents/$$a/Dockerfile \
			-t $(REGISTRY)/agent-$$a:$(TAG) . || exit 1; \
	done

docker-build-%:
	docker buildx build $(BUILDX_FLAGS) \
		-f agents/$*/Dockerfile \
		-t $(REGISTRY)/agent-$*:$(TAG) .

docker-push:
	docker push $(REGISTRY)/agent-redator:$(TAG)
	docker push $(REGISTRY)/agent-triador:$(TAG)
	docker push $(REGISTRY)/agent-especialista:$(TAG)
	docker push $(REGISTRY)/agent-handoff:$(TAG)

# ===================== Ambiente local (docker compose) =====================
# Caminho único para qualquer pessoa rodar o pipeline completo na própria
# máquina: sem credencial, sem cluster, sem configuração prévia.
#
#   make up       pipeline (ingest, 4 agentes)
#   make demo     pipeline + colheita local de entregas (Google Chat e Discord
#                 apontam para o sink; nada de webhook real é necessário)
#   make up-obs   pipeline + Prometheus/Grafana/Loki
#   make logs     acompanha os logs de todos os serviços
#   make down     derruba (os dados em ./data ficam)
#   make clean-local  derruba e apaga ./data e os volumes
COMPOSE ?= docker compose
# O .env é opcional; `docker compose --env-file .env` falharia sem o arquivo.
COMPOSE_ENV = $(wildcard .env)

# UID/GID do host: o sink grava as entregas com o dono certo, senão o
# arquivo sai root:root e `make ultima-entrega` falha com Permission denied.
export LOCAL_UID = $(shell id -u)
export LOCAL_GID = $(shell id -g)

local-env:
	@mkdir -p data/in data/out data/.state data/out/entregas
	@if [ ! -f .env ]; then \
		cp .env.example .env; \
		echo "criei .env a partir do .env.example (tudo vazio = funciona no demo)"; \
	fi
	@chmod 777 data data/in data/out data/.state 2>/dev/null || true

up: local-env
	$(COMPOSE) $(if $(COMPOSE_ENV),--env-file .env,) up -d --remove-orphans
	@echo ""
	@echo "pipeline no ar. Envie um incidente:"
	@echo "  make incident MSG='ERROR - senha=x\\nDAG etl_clientes task load failed'"
	@echo "  http://127.0.0.1:8081/ingest (use --data-binary @arquivo.txt)"

# CANAIS do demo: google_chat + discord. Explícito porque o .env gerado a
# partir do .env.example já traz CANAIS=google_chat e venceria o default.
DEMO_CANAIS ?= google_chat,discord

demo: local-env
	CANAIS=$(DEMO_CANAIS) $(COMPOSE) $(if $(COMPOSE_ENV),--env-file .env,) --profile demo up -d --remove-orphans
	@sleep 2
	@$(MAKE) --no-print-directory incident MSG='ERROR - senha=segredo token=abc\nDAG etl_clientes task load failed\nScheduler heartbeat missed'
	@echo ""
	@echo "demo rodando. Entrega local em data/out/entregas/ (make entregas)"

up-obs: local-env
	$(COMPOSE) $(if $(COMPOSE_ENV),--env-file .env,) --profile demo --profile obs up -d --remove-orphans
	@echo "Grafana: http://127.0.0.1:3000 (admin/admin) | Prometheus: http://127.0.0.1:9090"

down:
	$(COMPOSE) $(if $(COMPOSE_ENV),--env-file .env,) --profile demo --profile obs down

logs:
	$(COMPOSE) $(if $(COMPOSE_ENV),--env-file .env,) --profile demo logs -f --tail=50

ps:
	$(COMPOSE) $(if $(COMPOSE_ENV),--env-file .env,) --profile demo --profile obs ps

# Envia um incidente pela porta de entrada HTTP.
incident:
	@test -n "$(MSG)" || { echo "use: make incident MSG='texto do incidente'"; exit 1; }
	@TOKEN=$$(grep -E '^INGEST_AUTH_TOKEN=' .env 2>/dev/null | cut -d= -f2-); \
	if [ -n "$$TOKEN" ] && [ "$$TOKEN" != '""' ]; then \
		printf '%s' "$$(printf '$(MSG)')" | curl -sf -X POST http://127.0.0.1:8081/ingest \
			-H "Authorization: Bearer $$TOKEN" -H 'Content-Type: text/plain' --data-binary @- ; \
	else \
		printf '%s' "$$(printf '$(MSG)')" | curl -sf -X POST http://127.0.0.1:8081/ingest \
			-H 'Content-Type: text/plain' --data-binary @- ; \
	fi
	@echo ""

# O que o sink recebeu (canal local de demonstração).
entregas:
	@curl -sf http://127.0.0.1:8099/entregas || echo "sink não está no ar: use 'make demo'"

# Mostra a entrega mais recente de forma legível.
ultima-entrega:
	@ls -t data/out/entregas/*.json 2>/dev/null | head -1 | xargs -r cat

clean-local:
	$(COMPOSE) $(if $(COMPOSE_ENV),--env-file .env,) --profile demo --profile obs down -v
	rm -rf data

# ===================== Kubernetes (Helm é o ÚNICO caminho) =====================
# B-18: kustomize foi removido. Dois caminhos divergiam em silêncio — medido em
# 2026-12-19: 11 vars existiam só no kustomize (incluindo LLM_* e
# DISCORD_WEBHOOK_URL) e 8 só no Helm (SMTP_*, TEAMS_*). O chart é a fonte
# única; `tests/integration/test_paridade_deploy.py` impede a divergência de
# voltar.
RELEASE ?= incident-pipeline
CHART ?= charts/incident-pipeline
# Values por ambiente. `dev` é o deste cluster.
HELM_VALUES ?= charts/incident-pipeline/values-dev.yaml

deploy-dev: checar-contexto
	$(HELM) -n $(NAMESPACE) upgrade --install $(RELEASE) $(CHART) -f $(HELM_VALUES)

deploy-prod: checar-contexto
	$(HELM) -n $(NAMESPACE) upgrade --install $(RELEASE) $(CHART) -f charts/incident-pipeline/values-prod.yaml

diff-dev: checar-contexto
	$(HELM) -n $(NAMESPACE) diff upgrade $(RELEASE) $(CHART) -f $(HELM_VALUES)

diff-prod: checar-contexto
	$(HELM) -n $(NAMESPACE) diff upgrade $(RELEASE) $(CHART) -f charts/incident-pipeline/values-prod.yaml

undeploy-dev: checar-contexto
	$(HELM) -n $(NAMESPACE) uninstall $(RELEASE) --ignore-not-found

undeploy-prod: checar-contexto
	$(HELM) -n $(NAMESPACE) uninstall $(RELEASE) --ignore-not-found

# ===================== Local Development =====================
run-redator:
	$(PYTHON) -m redator $(ARGS)

run-triador:
	$(PYTHON) -m triador $(ARGS)

run-especialista:
	$(PYTHON) -m especialista $(ARGS)

run-handoff:
	$(PYTHON) -m handoff $(ARGS)

# Pipeline local completo
run-pipeline:
	@echo "=== Pipeline Local ==="
	@echo "1. Criando bruto.txt de teste..."
	@echo "ERROR - senha=secreto123 token=abc123\nDAG example_dag task task1 failed\nScheduler heartbeat missed" > /tmp/bruto.txt
	@echo "2. Redator..."
	$(PYTHON) -m redator /tmp/bruto.txt /tmp/limpo.txt
	@echo "3. Triador..."
	$(PYTHON) -m triador /tmp/limpo.txt
	@echo "4. Especialista (se ambíguo)..."
	@if grep -q '"ambíguo": true' /tmp/limpo.classificacao.json; then \
		$(PYTHON) -m especialista /tmp/limpo.classificacao.json; \
		ANALISE="--analise /tmp/limpo.classificacao.analise.json"; \
	else \
		echo "Classificação clara, pulando especialista"; \
		ANALISE=""; \
	fi; \
	echo "5. Handoff..."; \
	$(PYTHON) -m handoff /tmp/limpo.classificacao.json $$ANALISE --canais $(or $(CANAIS),slack)
	@echo "=== Pipeline Concluído ==="

# ===================== Utilities =====================
clean:
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name ".pytest_cache" -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name ".mypy_cache" -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name ".ruff_cache" -exec rm -rf {} + 2>/dev/null || true
	find . -name "*.pyc" -delete
	find . -name "*.pyo" -delete
	find . -name ".coverage" -delete
	rm -rf htmlcov .coverage coverage.xml

adr:
	@ls -la docs/adr/

# ===================== CI Simulation =====================
# Mesma sequência de comandos do .github/workflows/ci-cd.yaml, por pacote.
# A divergência entre `make` e o workflow foi o que deixou passar um CI
# quebrado em 2026-12: aqui os dois rodam exatamente os mesmos comandos.
ci: lint typecheck test e2e
	@echo "✓ CI passed locally (lint + typecheck + tests + e2e)"

# ===================== Version =====================
version:
	@grep '^version' shared/pyproject.toml agents/*/pyproject.toml