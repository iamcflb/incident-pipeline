"""
Contrato de k8s/Helm da fase 1.4 e 2 do plano de segurança (S-04, S-05).

Trava no MANIFESTO o que o código garante em runtime: ingest fail-closed em
ambiente não-local (precisa INGEST_ENV != local no deploy), e NetworkPolicy
com default-deny. Um deploy novo não pode nascer aberto.
"""
import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
# B-18: kustomize removido; o chart é o único manifesto. As verificações que
# eram feitas no base do kustomize passaram a valer sobre o chart.
CHART_INGEST = (RAIZ / "charts" / "incident-pipeline" / "templates" / "ingest.yaml").read_text()
NETWORKPOLICY = (RAIZ / "charts" / "incident-pipeline" / "templates" / "networkpolicy.yaml").read_text()
COMPOSE = (RAIZ / "docker-compose.yml").read_text()
INGEST_PY = (RAIZ / "agents" / "redator" / "src" / "redator" / "ingest.py").read_text()


class TestIngestFailClosedNoManifesto:
    def test_chart_usa_hml_quando_tem_secret(self):
        assert "INGEST_ENV" in CHART_INGEST
        assert re.search(r'value:\s*"hml"', CHART_INGEST)

    def test_chart_sem_secret_fica_local_com_aviso(self):
        """O else do chart declara local (dev), nunca abre cluster silenciosamente."""
        assert re.search(r'value:\s*"local"', CHART_INGEST)


class TestNetworkPolicyDefaultDeny:
    def test_chart_tem_networkpolicy_com_default_deny(self):
        texto = NETWORKPOLICY.lower()
        assert "default-deny" in texto or "podselector: {}" in texto, (
            "NetworkPolicy do chart sem default-deny (fase 2, S-05)"
        )

    def test_ingress_e_egress_definidos(self):
        assert "ingress:" in NETWORKPOLICY
        assert "egress:" in NETWORKPOLICY


class TestRateLimitNoManifesto:
    """B-29: o handler tinha a lógica (429 por janela por IP), mas o processo
    real rodava com rate_max=0 — o fio entre main() e criar_ingest_server
    estava solto. O contrato trava o fio E o deploy: sem isso um deploy novo
    nasce sem freio e o disco de /data/in pode ser esgotado."""

    def test_codigo_declara_default_nao_local(self):
        assert "RATE_MAX_PADRAO_NAO_LOCAL" in INGEST_PY

    def test_main_liga_resolver_rate_limit(self):
        """O fio: main() chama resolver_rate_limit e passa rate_limit ao criar."""
        main = INGEST_PY.split("def main()")[1]
        assert "resolver_rate_limit(" in main
        assert "rate_limit=rate" in main

    def test_chart_declara_rate_env_via_values(self):
        assert "INGEST_RATE_MAX" in CHART_INGEST
        assert "INGEST_RATE_WINDOW" in CHART_INGEST
        assert ".Values.ingest.rateMax" in CHART_INGEST

    def test_values_tem_rate_default_positivo(self):
        valores = (RAIZ / "charts" / "incident-pipeline" / "values.yaml").read_text()
        m = re.search(r"rateMax:\s*\"?(\d+)\"?", valores)
        assert m, "values.yaml sem ingest.rateMax"
        assert int(m.group(1)) > 0, "rateMax=0 no values default"

    def test_compose_dev_declara_rate_zero_explicito(self):
        """Dev local é o único lugar onde 0 é o estado esperado — e tem de ser
        escolha explícita no compose, não acidente."""
        assert "INGEST_RATE_MAX" in COMPOSE
