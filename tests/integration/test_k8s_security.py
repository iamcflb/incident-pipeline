"""
Testes de postura de segurança nos manifests Kubernetes e Dockerfiles.

Desde o B-18 (caminho único) a fonte é o CHART Helm. Os testes leem o
`helm template`, não YAML estático: um `if` no template pode remover campo de
segurança e o arquivo em si continuaria parecendo correto.

Usa apenas stdlib + helm (sem PyYAML direto para os Dockerfiles).
"""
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
        import yaml

        docs = [d for d in yaml.safe_load_all(_render()) if d and d.get("kind") == "Deployment"]
        por_nome = {d["metadata"]["name"]: d for d in docs}

        for agente in AGENTES:
            dep = por_nome.get(f"agent-{agente}")
            assert dep is not None, f"deployment agent-{agente} ausente"
            pod = dep["spec"]["template"]["spec"]
            cont = pod["containers"][0]
            ctx = cont.get("securityContext") or {}

            assert pod.get("automountServiceAccountToken") is False, agente
            assert ctx.get("allowPrivilegeEscalation") is False, agente
            assert ctx.get("readOnlyRootFilesystem") is True, agente
            assert (pod.get("securityContext") or {}).get("seccompProfile", {}).get("type") == "RuntimeDefault", agente
            assert "ALL" in (ctx.get("capabilities", {}).get("drop") or []), agente
            assert not any(
                e.get("name") == "LOG_LEVEL" and e.get("value") == "DEBUG" for e in (cont.get("env") or [])
            ), f"{agente} com LOG_LEVEL=DEBUG no default"

            monta_in = any(
                v.get("mountPath", "").startswith("/data/in") for v in (cont.get("volumeMounts") or [])
            )
            if agente == "redator":
                assert monta_in, "redator precisa de /data/in"
            else:
                assert not monta_in, f"{agente} não pode montar /data/in (contém logs brutos)"

    def test_networkpolicy_registrada_e_default_deny(self):
        import yaml

        render = _render()
        netpols = {
            d["metadata"]["name"]
            for d in yaml.safe_load_all(render)
            if d and d.get("kind") == "NetworkPolicy"
        }
        assert "incident-pipeline-default-deny" in netpols, netpols
        assert "incident-pipeline-allow-dns" in netpols, netpols
        assert "incident-pipeline-allow-egress-especialista-handoff" in netpols, netpols

    def test_dockerfiles_usam_multistage_sem_gcc_no_runtime(self):
        for agente in AGENTES:
            df = (RAIZ / "agents" / agente / "Dockerfile").read_text(encoding="utf-8")
            estagios = df.split("FROM python:3.11-slim")
            assert len(estagios) == 3, f"{agente}/Dockerfile precisa de build multi-stage"
            runtime = estagios[2]
            assert "gcc" not in runtime, f"{agente}/Dockerfile não deve instalar gcc no runtime"
            assert "USER appuser" in runtime
