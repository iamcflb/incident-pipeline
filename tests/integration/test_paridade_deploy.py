"""
Paridade entre os dois caminhos de deploy do incident-pipeline (B-18).

CONTEXTO — POR QUE ESTE TESTE EXISTE
    O projeto tinha dois caminhos: `charts/incident-pipeline` (Helm) e
    `k8s/` (kustomize). Eles divergiram em silêncio por várias versões. Medido em
    2026-12-19, antes da unificação:

        só no Helm      : 8 vars (SMTP_*, EMAIL_*, TEAMS_WEBHOOK_URL, HTTP_IP_FAMILY)
        só no kustomize : 11 vars (LLM_*, DISCORD_WEBHOOK_URL, RETENTION_DAYS,
                          PADROES_*, PALAVRAS_CHAVE_PATH, BASE_CONHECIMENTO_PATH,
                          HANDOFF_ESPERA_ANALISE_SEGUNDOS)

    O efeito documentado no backlog: "o wiring de LLM ficou ausente só no
    kustomize por várias versões" — o agente subia, `USAR_LLM=true`, e caía no
    fallback estático porque `LLM_BASE_URL` não existia naquele caminho.

DECISÃO: HELM É O ÚNICO CAMINHO
    `k8s/` foi removido. Este teste garante que o chart declare TODA env que o
    código lê — inclusive as que antes só existiam no kustomize. Se alguém
    adicionar `os.getenv("X")` no watcher sem colocar no chart, isto falha.

    O companion de `tests/integration/test_manifests_codigo.py`, que fazia essa
    checagem contra o manifest do kustomize, foi apontado para o chart.
"""
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[2]
CHART = RAIZ / "charts" / "incident-pipeline"
WATCHERS = {
    "redator": RAIZ / "agents" / "redator" / "watcher.py",
    "triador": RAIZ / "agents" / "triador" / "watcher.py",
    "especialista": RAIZ / "agents" / "especialista" / "watcher.py",
    "handoff": RAIZ / "agents" / "handoff" / "watcher.py",
}

# Env que cada agente lê do ambiente no watcher.
ENV_DE_CODIGO = re.compile(r'os\.getenv\(\s*"([A-Z][A-Z0-9_]{3,})"')

# Valores que ligam os blocos condicionais do chart — sem eles, várias env não
# são renderizadas e o teste daria falso negativo.
# Os DOIS modos de padrões de redação são renderizados em rodadas diferentes:
# `PADROES_CUSTOMIZADOS_PATH` (ConfigMap) e `PADROES_CUSTOMIZADOS` (inline) são
# alternativas mutuamente exclusivas. O teste roda uma vez por modo e une as
# envs — senão acusaria falta de uma delas por causa do próprio if/else.
VALUES_PARIDADE = """
settingsConfigMap: pipeline-settings
customConfig:
  redactionPatternsConfigMap: {patterns_cm}
  redactionPatternsInline: {patterns_inline}
  triadorKeywordsConfigMap: k
  especialistaKbConfigMap: kb
"""


def _helm_disponivel() -> bool:
    return shutil.which("helm") is not None or shutil.which("microk8s") is not None


def _rendered_env() -> dict[str, set[str]]:
    """Env declarada por cada deployment no `helm template`, por componente."""
    import yaml

    helm = "helm" if shutil.which("helm") else "microk8s helm"
    por_componente: dict[str, set[str]] = {}

    for cm, inline in (('"p"', '""'), ('""', '"a\nb"')):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(VALUES_PARIDADE.format(patterns_cm=cm, patterns_inline=inline))
            values = f.name
        cmd = f"{helm} template t {CHART} -n agent-system -f {values}"
        proc = subprocess.run(
            cmd.split(), capture_output=True, text=True, timeout=120, check=False
        )
        assert proc.returncode == 0, f"helm template falhou:\n{proc.stderr}"

        for doc in yaml.safe_load_all(proc.stdout):
            if not doc or doc.get("kind") != "Deployment":
                continue
            nome = doc["metadata"]["name"].removeprefix("agent-")
            containers = doc["spec"]["template"]["spec"]["containers"]
            envs = {e["name"] for e in (containers[0].get("env") or [])}
            por_componente.setdefault(nome, set()).update(envs)
    return por_componente


@pytest.mark.skipif(not _helm_disponivel(), reason="helm não disponível")
def test_chart_declara_toda_env_lida_pelo_codigo() -> None:
    """A regressão que motivou o B-18: env no código, ausente no manifest."""
    renderizadas = _rendered_env()
    problemas: list[str] = []

    for componente, caminho in WATCHERS.items():
        if not caminho.exists():
            continue
        lidas = set(ENV_DE_CODIGO.findall(caminho.read_text(encoding="utf-8")))
        # Só as que têm default: sem default o código quebra no start, e o
        # chart teria que declarar obrigatoriamente. Tratamos as duas.
        declaradas = renderizadas.get(componente, set())
        faltando = sorted(lidas - declaradas)
        if faltando:
            problemas.append(f"{componente}: {faltando}")

    assert not problemas, (
        "env lida pelo watcher mas ausente no chart Helm (B-18):\n  "
        + "\n  ".join(problemas)
    )


@pytest.mark.skipif(not _helm_disponivel(), reason="helm não disponível")
def test_kustomize_foi_removido() -> None:
    """Um único caminho de deploy. Se `k8s/` voltar, a divergência volta."""
    assert not (RAIZ / "k8s").exists(), (
        "k8s/ (kustomize) reapareceu. B-18 decidiu por caminho ÚNICO (Helm). "
        "Dois caminhos divergem em silêncio — foi assim que o wiring de LLM "
        "ficou ausente de um deles por várias versões."
    )


@pytest.mark.skipif(not _helm_disponivel(), reason="helm não disponível")
def test_chart_nao_cria_secret() -> None:
    """Secret vem de fora (`existingSecret`) — o chart não pode zerá-lo.

    O equivalente Helm do bug B-21 do kustomize: um `secretGenerator`/Secret
    vazio recriado a cada apply apagava as credenciais. Verificado no cluster:
    15 de 16 chaves zeradas e o handoff em retry infinito.
    """
    helm = "helm" if shutil.which("helm") else "microk8s helm"
    proc = subprocess.run(
        f"{helm} template t {CHART} -n agent-system".split(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0
    import yaml

    kinds = [d.get("kind") for d in yaml.safe_load_all(proc.stdout) if d]
    assert "Secret" not in kinds, (
        "o chart criou um Secret. Credencial entra por `existingSecret`; "
        "Secret no chart é apagado a cada upgrade (B-21)."
    )
