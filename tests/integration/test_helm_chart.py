"""
Valida invariantes do chart Helm GitOps-ready em charts/incident-pipeline/.

Usa stdlib por padrão (roda no CI mesmo sem o binário `helm`) e executa
`helm lint` + `helm template` automaticamente quando `helm` está no PATH.
"""
import shutil
import subprocess
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
CHART = RAIZ / "charts" / "incident-pipeline"
TEMPLATES = CHART / "templates"


class TestHelmChart:
    """Garante boas práticas de GitOps e segurança no chart Helm."""

    def test_chart_nao_gera_secret_vazio(self):
        """Secrets devem vir de existingSecret (SealedSecrets/Vault), nunca do chart."""
        for tpl in TEMPLATES.glob("*.yaml"):
            conteudo = tpl.read_text(encoding="utf-8")
            assert "kind: Secret" not in conteudo, f"{tpl.name} não deve declarar kind: Secret"

    def test_values_declara_existing_secret_e_pss(self):
        values = (CHART / "values.yaml").read_text(encoding="utf-8")
        assert 'existingSecret: "agent-secrets"' in values
        assert "readOnlyRootFilesystem: true" in values
        assert "allowPrivilegeEscalation: false" in values
        assert "type: RuntimeDefault" in values
        assert "redactionPatternsConfigMap:" in values
        assert "especialistaKbConfigMap:" in values

    def test_templates_isolam_data_in_e_desabilitam_automount(self):
        deployments = (TEMPLATES / "deployments.yaml").read_text(encoding="utf-8")
        sas = (TEMPLATES / "serviceaccount.yaml").read_text(encoding="utf-8")
        assert "automountServiceAccountToken: false" in sas
        assert deployments.count("automountServiceAccountToken: false") == 4
        # Apenas agent-redator monta subPath: in nos deployments dos 4 agentes
        assert deployments.count("subPath: in") == 1

    def test_pods_tem_anotacoes_de_scrape(self):
        """Sem `prometheus.io/scrape` o /metrics nunca é coletado (regressão B-10).

        Vale para os 4 watchers. O ingest expõe só /health, então anotá-lo
        faria o Prometheus scrapear um 404.
        """
        deployments = (TEMPLATES / "deployments.yaml").read_text(encoding="utf-8")
        ingest = (TEMPLATES / "ingest.yaml").read_text(encoding="utf-8")
        assert deployments.count("prometheus.io/scrape") == 4
        assert "prometheus.io/scrape" not in ingest

    def test_ingest_ligado_por_padrao(self):
        """A porta de entrada não pode depender de `--set ingest.enabled=true`."""
        values = (CHART / "values.yaml").read_text(encoding="utf-8")
        bloco = values.split("ingest:", 1)[1].split("\nmetrics:", 1)[0]
        assert "enabled: true" in bloco, "ingest deve vir ligado por padrão"

    def test_helm_lint_e_template_quando_disponivel(self):
        helm = shutil.which("helm")
        if not helm:
            return
        lint = subprocess.run(
            [helm, "lint", str(CHART)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert lint.returncode == 0, lint.stdout + lint.stderr

        render = subprocess.run(
            [
                helm,
                "template",
                "incident-pipeline",
                str(CHART),
                "--set",
                "ingest.enabled=true",
                "--set",
                "metrics.serviceMonitor.enabled=true",
                "--set",
                "customConfig.redactionPatternsConfigMap=custom-patterns",
                "--set",
                "customConfig.triadorKeywordsConfigMap=custom-keywords",
                "--set",
                "customConfig.especialistaKbConfigMap=custom-kb",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert render.returncode == 0, render.stderr
        assert "kind: ServiceMonitor" in render.stdout
        assert "name: agent-ingest" in render.stdout
        assert "kind: Secret" not in render.stdout

    def test_servicemonitor_nao_inclui_ingest(self):
        """O ingest só tem /health — incluí-lo no selector criaria target down."""
        tpl = (TEMPLATES / "servicemonitor.yaml").read_text(encoding="utf-8")
        # strip comentários: o cabecalho CITA agent-ingest para explicar por que
        # ele fica de fora; o que importa e' o spec.
        codigo = "\n".join(ln for ln in tpl.splitlines() if not ln.lstrip().startswith("#"))
        assert "matchExpressions" in codigo
        assert "component" in codigo
        assert "ingest" not in codigo, "ingest nao expoe /metrics"

    def test_alertas_da_ferramenta_ligaveis(self):
        """B-16: PrometheusRule cobre falhas, retry preso e scrape caído."""
        tpl = (TEMPLATES / "prometheusrule.yaml").read_text(encoding="utf-8")
        assert "kind: PrometheusRule" in tpl
        for metrica in (
            "agent_pipeline_failures_total",
            "agent_pipeline_retry_pending",
            "up{job=~",
        ):
            assert metrica in tpl, f"alerta sem {metrica}"
        values = (CHART / "values.yaml").read_text(encoding="utf-8")
        assert "alerts:" in values

    def test_alerta_de_scrape_usa_o_job_que_o_prometheus_realmente_cria(self):
        """Regressao: o label `job` e o NOME DO SERVICE, nao o nome do chart.

        O Prometheus operador nomeia o job do alvo pelo Service. Os Services do
        chart sao `agent-<componente>`, entao o job e `agent-redator` etc. — o
        seletor antigo (`up{job=~".*incident-pipeline.*"}`) casava ZERO series
        e o alerta nunca disparava (medido no cluster, 2026-12-20).
        """
        codigo = "\n".join(
            ln
            for ln in (TEMPLATES / "prometheusrule.yaml").read_text(encoding="utf-8").splitlines()
            if not ln.lstrip().startswith("#")
        )
        linha = next(ln for ln in codigo.splitlines() if "up{job=~" in ln)
        assert "incident-pipeline" not in linha, (
            "o job nao tem o nome do chart: e agent-<componente>"
        )
        # Todo componente que expoe /metrics precisa estar no seletor.
        for componente in ("redator", "triador", "especialista", "handoff"):
            assert componente in linha, f"seletor do alerta sem {componente}"
        assert "ingest" not in linha, "ingest nao tem /metrics"

    def test_dev_nao_cria_pvc_proprio_usa_existing_claim(self):
        """O PVC do pipeline e declarado fora do chart no repo `infra`.

        O PVC vivo `incident-pipeline-data` nasceu no release 1.0.0 como
        `microk8s-hostpath` (antes de o `local-path` voltar a ser o unico
        default — MEM-0021 do `infra`) e guarda o historico migrado do antigo
        `agent-data-pvc`. Se o chart voltar a renderizar o PVC (`existingClaim`
        vazio), o `helm upgrade` tentaria cria-lo do zero e, com
        `reclaimPolicy: Delete`, o dado ia junto.
        """
        values_dev = (CHART / "values-dev.yaml").read_text(encoding="utf-8")
        assert "existingClaim: incident-pipeline-data" in values_dev

        helm = shutil.which("helm")
        if not helm:
            return
        render = subprocess.run(
            [helm, "template", "incident-pipeline", str(CHART), "-n", "agent-system",
             "-f", str(CHART / "values-dev.yaml")],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert render.returncode == 0, render.stderr
        assert "kind: PersistentVolumeClaim" not in render.stdout, (
            "com storage.existingClaim o chart nao pode renderizar PVC proprio"
        )
        assert render.stdout.count("claimName: incident-pipeline-data") >= 5, (
            "os 4 agentes + ingest precisam montar o PVC existente"
        )
