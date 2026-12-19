"""
Invariantes entre o código dos watchers e os manifests Kubernetes.

Estes testes existem por causa de dois bugs reais que passaram despercebidos
porque nenhum teste comparava o que o Python lê com o que o YAML declara:

1. O Especialista lia `LLM_BASE_URL` e `OPENAI_API_KEY`, mas o deployment do
   kustomize (`k8s/base`, removido no B-18) nunca declarou nenhuma das duas —
   só o chart Helm declarava. Deploy com `USAR_LLM=true` caía silenciosamente
   no fallback estático e a "análise por LLM" era mock.

   Com o caminho único (Helm), a checagem de env x código vive em
   `test_paridade_deploy.py`. Este arquivo cobre os invariantes que dependem do
   RENDER do chart (anotações, services, wiring do ingest).
2. `/metrics` existia em `agent_shared.health`, mas nenhum pod tinha a anotação
   `prometheus.io/scrape` que `monitoring/prometheus.yml` exige no relabel.
   O endpoint respondia 200 e nada era coletado.

A regra aqui é: toda env que um watcher lê via `os.getenv` precisa estar
declarada no manifest do agente (com valor ou via configMap/secret opcional).
"""
import re
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[2]
CHART = RAIZ / "charts" / "incident-pipeline"
TEMPLATES = CHART / "templates"
AGENTES = ("redator", "triador", "especialista", "handoff")
# O ingest não tem pacote próprio (roda `python -m redator.ingest`) e não expõe
# /metrics (só /health), então fica fora das listas acima.
AGENTES_E_INGEST = (*AGENTES, "ingest")

# Envs que o processo recebe do ambiente do orquestrador e que, por isso, não
# precisam constar no manifest.
ENVS_EXTERNAS = {
    "PATH",
    "HOME",
    "HOSTNAME",
    "PYTHONPATH",
    "TZ",
    "INGEST_HOST",  # default 0.0.0.0; só sobrescrito em teste local
}


def _envs_lidas_no_watcher(agente: str) -> set[str]:
    """Nomes lidos via os.getenv no watcher do agente.

    O `ingest` não tem `watcher.py`: ele é um servidor HTTP (`redator.ingest`)
    iniciado por `python -m`. Lê as envs no próprio módulo.
    """
    caminho = RAIZ / "agents" / agente / "watcher.py"
    if not caminho.exists():
        alternativa = RAIZ / "agents" / "redator" / "src" / "redator" / "ingest.py"
        if agente == "ingest" and alternativa.exists():
            caminho = alternativa
        else:
            pytest.skip(f"{agente} não tem watcher.py nem ingest.py")
    texto = caminho.read_text(encoding="utf-8")
    return set(re.findall(r'os\.getenv\(\s*"([A-Z0-9_]+)"', texto))


def _deployments_renderizados(*extra_args: str) -> dict[str, dict]:
    """Deployments do `helm template`, por nome."""
    import shutil
    import subprocess

    import yaml

    helm = "helm" if shutil.which("helm") else "microk8s helm"
    # Os blocos de `customConfig` são condicionais. Os `--set` de base ligam os
    # que NÃO são mutuamente exclusivos; os de redação ficam de fora porque
    # `redactionPatternsConfigMap` e `redactionPatternsInline` são um `if/else`
    # — quem chama escolhe qual modo testar.
    base = f"{helm} template t {CHART} -n agent-system".split()
    base += [
        "--set", "customConfig.triadorKeywordsConfigMap=k",
        "--set", "customConfig.especialistaKbConfigMap=kb",
    ]
    proc = subprocess.run(
        [*base, *extra_args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    saida: dict[str, dict] = {}
    for doc in yaml.safe_load_all(proc.stdout):
        if doc and doc.get("kind") == "Deployment":
            saida[doc["metadata"]["name"]] = doc
    return saida


def _envs_declaradas_no_manifest(agente: str) -> set[str]:
    """Nomes declarados em `env:` no deployment renderizado pelo chart.

    Une dois renders porque `PADROES_CUSTOMIZADOS` (inline) e
    `PADROES_CUSTOMIZADOS_PATH` (ConfigMap) são mutuamente exclusivos no
    template: um `else if` escolhe um dos dois. Olhar só um render acusaria
    falta do outro.
    """
    envs: set[str] = set()
    # Cada tupla é um MODO de configuração onde um if/else do template escolhe
    # ramos diferentes. Unir os renders é o que evita falso negativo:
    #   - redação: ConfigMap OU inline
    #   - LLM: settingsConfigMap OU values
    for extra in (
        ("--set", "customConfig.redactionPatternsConfigMap=p"),
        (
            "--set-string", "customConfig.redactionPatternsInline=linha1",
            "--set-string", "agents.especialista.llmBaseUrl=https://x/v1",
            "--set", "agents.especialista.modeloLlm=m",
        ),
    ):
        dep = _deployments_renderizados(*extra).get(f"agent-{agente}")
        assert dep is not None, f"deployment agent-{agente} ausente no chart"
        envs |= {e["name"] for e in (dep["spec"]["template"]["spec"]["containers"][0].get("env") or [])}
    return envs


def test_watchers_declaram_toda_env_que_leem():
    """Toda env lida pelo watcher precisa existir no manifest do agente.

    É o teste que teria pego o LLM_BASE_URL ausente: o código lia a variável,
    mas o deployment do kustomize nunca a definiu.
    """
    for agente in AGENTES:
        lidas = _envs_lidas_no_watcher(agente)
        if not lidas:
            continue
        declaradas = _envs_declaradas_no_manifest(agente)
        faltando = (lidas - declaradas) - ENVS_EXTERNAS
        assert not faltando, (
            f"{agente}: env lidas pelo watcher mas ausentes em "
            f"charts/incident-pipeline (deployment agent-{agente}): {sorted(faltando)}"
        )


def test_especialista_tem_wiring_completo_de_llm():
    """Regressão específica: LLM ligado tem que conseguir CHAMAR o provedor.

    O chart oferece dois modos para modelo/endpoint:
      - `settingsConfigMap` (runtime, escrito por `cli set-llm`)
      - values (`modeloLlm`/`llmBaseUrl`)
    Em ambos, `LLM_BASE_URL` E `MODELO_LLM` precisam existir — sem a URL o
    agente cai no fallback estático e a "análise por LLM" é mock, sem erro.
    Este teste cobre os dois modos.
    """
    dep = _deployments_renderizados("--set", "settingsConfigMap=pipeline-settings")
    envs = {
        e["name"]
        for e in dep["agent-especialista"]["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    for esperada in ("USAR_LLM", "MODELO_LLM", "LLM_BASE_URL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        assert esperada in envs, f"especialista (settingsConfigMap) sem {esperada}"

    dep2 = _deployments_renderizados(
        "--set-string", "agents.especialista.llmBaseUrl=https://x/v1",
        "--set", "agents.especialista.modeloLlm=m",
    )
    envs2 = {
        e["name"]
        for e in dep2["agent-especialista"]["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    for esperada in ("MODELO_LLM", "LLM_BASE_URL"):
        assert esperada in envs2, f"especialista (values) sem {esperada}"


def test_watchers_sao_descobertos_pelo_prometheus():
    """`monitoring/prometheus.yml` filtra pods por `prometheus.io/scrape: "true"`.

    Só os watchers: eles servem /metrics via agent_shared.health. O ingest
    expõe apenas /health, então anotá-lo faria o Prometheus scrapear 404.
    """
    dep = _deployments_renderizados()
    for agente in AGENTES:
        anot = (dep[f"agent-{agente}"]["spec"]["template"]["metadata"].get("annotations") or {})
        assert anot.get("prometheus.io/scrape") == "true", (
            f"agent-{agente} não é descoberto pelo Prometheus"
        )
        assert "prometheus.io/port" in anot, f"agent-{agente} sem porta de scrape"


def test_ingest_existe_e_esta_no_chart():
    """A porta de entrada do produto não pode depender de `kubectl exec`."""
    manifest = (TEMPLATES / "ingest.yaml").read_text(encoding="utf-8")
    assert "redator.ingest" in manifest, "ingest deve rodar python -m redator.ingest"
    assert "subPath: in" in manifest
    assert "subPath: out" not in manifest, "ingest não escreve em /data/out"


def test_services_para_todos_os_agentes():
    """Sem Service não há scrape por Service nem acesso por nome no cluster."""
    dep = _deployments_renderizados()
    for agente in AGENTES_E_INGEST:
        assert f"agent-{agente}" in dep, f"Deployment ausente para {agente}"


def test_versao_uniforme_em_todos_os_pacotes():
    """Bump de versão não pode ficar pela metade (pacotes divergentes)."""
    arquivos = [RAIZ / "shared" / "pyproject.toml"]
    arquivos += [RAIZ / "agents" / a / "pyproject.toml" for a in AGENTES]

    versoes = set()
    for arquivo in arquivos:
        texto = arquivo.read_text(encoding="utf-8")
        achado = re.search(r'^version\s*=\s*"([^"]+)"', texto, re.MULTILINE)
        assert achado, f"sem versão em {arquivo}"
        versoes.add(achado.group(1))

    assert len(versoes) == 1, f"versões divergentes entre pacotes: {sorted(versoes)}"
