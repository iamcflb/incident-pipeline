"""
Extração da identidade do incidente a partir do texto do Alertmanager (B-24).

O ingest formata o webhook assim (contrato entre ingest e triador):

    ALERTMANAGER status=firing receiver=default
    [FIRING] KubePodCrashLooping severity=critical alertname=KubePodCrashLooping
    namespace=observability pod=alloy-zk85j severity=critical
      summary: alloy em CrashLoopBackOff

Antes deste campo, o triador classificava `kubernetes` e descartava o
`alertname`/`pod` — todo alerta virava o mesmo título `🔴 [KUBERNETES] Critical`.
"""
from triador.main import TriadorAgent

TEXTO_ALERTA = (
    "ALERTMANAGER status=firing receiver=default\n"
    "[FIRING] KubePodCrashLooping severity=critical alertname=KubePodCrashLooping "
    "namespace=observability pod=alloy-zk85j severity=critical\n"
    "  summary: alloy em CrashLoopBackOff\n"
)


def test_extrai_alertname() -> None:
    assert TriadorAgent._extrair_campo(TEXTO_ALERTA, "alertname") == "KubePodCrashLooping"


def test_extrai_pod_como_componente() -> None:
    assert TriadorAgent._extrair_campo(TEXTO_ALERTA, "pod") == "alloy-zk85j"


def test_extrai_node_quando_pod_nao_existe() -> None:
    texto = "[FIRING] NodeDown severity=critical alertname=NodeDown node=zoio"
    assert TriadorAgent._extrair_campo(texto, "node") == "zoio"


def test_campo_ausente_devolve_none() -> None:
    """Log genérico, sem rótulos: não pode inventar identidade."""
    assert TriadorAgent._extrair_campo("ERROR genérico de log", "alertname") is None


def test_nao_confunde_campo_parcial() -> None:
    """`mypod=x` não pode casar com a busca por `pod=`."""
    assert TriadorAgent._extrair_campo("x mypod=errado y", "pod") is None


def test_ultimo_campo_da_linha_e_lido() -> None:
    """O rótulo pode ser o último da linha, sem espaço depois."""
    assert TriadorAgent._extrair_campo("a=1 pod=ultimo", "pod") == "ultimo"
