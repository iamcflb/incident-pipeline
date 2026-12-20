"""
Testes de postura de segurança nos manifests Kubernetes e Dockerfiles.

Desde o B-18 (caminho único) a fonte é o CHART Helm. Os testes leem o
`helm template`, não YAML estático: um `if` no template pode remover campo de
segurança e o arquivo em si continuaria parecendo correto.

Usa apenas stdlib + helm (sem PyYAML direto para os Dockerfiles).
"""
import re
import shutil
import subprocess
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
CHART = RAIZ / "charts" / "incident-pipeline"
AGENTES = ("redator", "triador", "especialista", "handoff")


def _render() -> str:
    helm = "helm" if shutil.which("helm") else "microk8s helm"
    proc = subprocess.run(
        f"{helm} template t {CHART} -n agent-system".split(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


class TestK8sHardening:
    """Garante least privilege, isolamento de /data/in, PSS e NetworkPolicy."""

    def test_rbac_nao_concede_leitura_de_secrets_nem_automount(self):
        render = _render()
        # O chart não declara Role namespaced; RBAC é só ServiceAccount.
        assert "kind: Role\n" not in render
        # Segredo é lido só por env (`secretKeyRef`), nunca listado via RBAC.
        assert "secrets" not in render.split("kind: ServiceAccount")[0]
        assert render.count("automountServiceAccountToken: false") >= 4

    def test_deployments_aplicam_pss_e_isolam_data_in(self):
        from helm_text import deployments

        por_nome = deployments()
        for agente in AGENTES:
            doc = por_nome.get(f"agent-{agente}")
            assert doc is not None, f"deployment agent-{agente} ausente"
            # PSS: campos do pod e do container presentes no documento.
            assert "automountServiceAccountToken: false" in doc, agente
            assert "allowPrivilegeEscalation: false" in doc, agente
            assert "readOnlyRootFilesystem: true" in doc, agente
            assert "type: RuntimeDefault" in doc, agente
            assert "- ALL" in doc, agente
            # LOG_LEVEL=DEBUG nunca no default (o render sem --set e' INFO).
            assert not re.search(r"name:\s+LOG_LEVEL\s*\n\s+value:\s*\"?DEBUG", doc), (
                f"{agente} com LOG_LEVEL=DEBUG no default"
            )
            # Isolamento de /data/in: só o redator monta.
            monta_in = bool(re.search(r"mountPath:\s*/data/in", doc))
            if agente == "redator":
                assert monta_in, "redator precisa de /data/in"
            else:
                assert not monta_in, f"{agente} não pode montar /data/in (contém logs brutos)"

    def test_networkpolicy_registrada_e_default_deny(self):
        from helm_text import docs, kind, metadata_name

        nomes = {metadata_name(d) for d in docs(_render()) if kind(d) == "NetworkPolicy"}
        assert "incident-pipeline-default-deny" in nomes, nomes
        assert "incident-pipeline-allow-dns" in nomes, nomes
        assert "incident-pipeline-allow-egress-especialista-handoff" in nomes, nomes

    def test_dockerfiles_usam_multistage_sem_gcc_no_runtime(self):
        for agente in AGENTES:
            df = (RAIZ / "agents" / agente / "Dockerfile").read_text(encoding="utf-8")
            estagios = df.split("FROM python:3.11-slim")
            assert len(estagios) == 3, f"{agente}/Dockerfile precisa de build multi-stage"
            runtime = estagios[2]
            assert "gcc" not in runtime, f"{agente}/Dockerfile não deve instalar gcc no runtime"
            assert "USER appuser" in runtime
