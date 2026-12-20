"""
Helper stdlib para ler o render do Helm nos testes de integração.

O job `Test Integration` do CI instala apenas os pacotes do repo (sem PyYAML) —
decisão registrada no commit a7c2ddc. Portanto estes testes leem o texto do
`helm template` com regex em vez de `yaml.safe_load`. É menos elegante, mas
mantém o contrato do CI: integração com stdlib.

Os helpers cobrem só o que os testes precisam: separar documentos do
`helm template`, identificar kind/name, extrair env e anotações de um
Deployment.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
CHART = RAIZ / "charts" / "incident-pipeline"


def render(*extra_args: str) -> str:
    """Roda `helm template` e devolve o YAML como texto."""
    helm = "helm" if shutil.which("helm") else "microk8s helm"
    base = f"{helm} template t {CHART} -n agent-system".split()
    proc = subprocess.run(
        [*base, *extra_args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def docs(texto: str) -> list[str]:
    """Separa o render em documentos, pelo `---` em linha própria."""
    saida: list[str] = []
    atual: list[str] = []
    for linha in texto.splitlines():
        if linha.strip() == "---":
            if any(x.strip() for x in atual):
                saida.append("\n".join(atual))
            atual = []
        else:
            atual.append(linha)
    if any(x.strip() for x in atual):
        saida.append("\n".join(atual))
    return saida


def kind(doc: str) -> str:
    m = re.search(r"^kind:\s*(\S+)", doc, re.MULTILINE)
    return m.group(1) if m else ""


def metadata_name(doc: str) -> str:
    """Primeiro `name:` do bloco `metadata:` (indentado com 2 espaços)."""
    m = re.search(r"^metadata:\n(?:.*\n)*?^  name:\s*(\S+)", doc, re.MULTILINE)
    return m.group(1) if m else ""


def deployments(texto: str | None = None, *extra_args: str) -> dict[str, str]:
    """Deployments renderizados, por nome -> documento em texto."""
    texto = texto if texto is not None else render(*extra_args)
    saida: dict[str, str] = {}
    for doc in docs(texto):
        if kind(doc) == "Deployment":
            nome = metadata_name(doc)
            if nome:
                saida[nome] = doc
    return saida


def env_names(doc: str) -> set[str]:
    """Nomes de env declarados no documento (convenção: MAIÚSCULAS)."""
    return set(re.findall(r"^\s*-\s*name:\s*([A-Z0-9_]+)\s*$", doc, re.MULTILINE))


def annotations(doc: str) -> dict[str, str]:
    """Anotações `chave: valor` do bloco `annotations:` de um Deployment."""
    bloco = re.search(r"^(\s*)annotations:\n((?:\1\s+.*\n?)*)", doc, re.MULTILINE)
    if not bloco:
        return {}
    saida: dict[str, str] = {}
    for linha in bloco.group(2).splitlines():
        m = re.match(r"\s*([A-Za-z0-9_.\-/]+):\s*(.*)", linha)
        if m:
            saida[m.group(1)] = m.group(2).strip().strip('"')
    return saida
