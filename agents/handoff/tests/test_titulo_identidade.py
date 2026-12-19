"""
Identidade do incidente no título do alerta (B-24).

Bug medido em 2026-12-19: todo alerta chegava ao Discord com o título
`🔴 [KUBERNETES] Critical`. O operador não distinguia o pod do alloy, o nó ou o
próprio Alertmanager — os três produziam o mesmo título. O `alertname` e o
`pod` vinham nos rótulos do Alertmanager e eram descartados pela triagem.

O texto que o ingest produz (contrato entre ingest e triador):

    ALERTMANAGER status=firing receiver=default
    [FIRING] KubePodCrashLooping severity=critical alertname=KubePodCrashLooping namespace=observability pod=alloy-zk85j severity=critical
      summary: alloy em CrashLoopBackOff
"""
from agent_shared.schemas import (
    AgenteRole,
    ClassificacaoOutput,
    Dominio,
    HandoffConfig,
    Severidade,
)

from handoff.main import HandoffAgent

TEXTO_ALERTA = (
    "ALERTMANAGER status=firing receiver=default\n"
    "[FIRING] KubePodCrashLooping severity=critical alertname=KubePodCrashLooping "
    "namespace=observability pod=alloy-zk85j severity=critical\n"
    "  summary: alloy em CrashLoopBackOff\n"
)


def _agent(canais: list[str] | None = None) -> HandoffAgent:
    return HandoffAgent(
        HandoffConfig(
            role=AgenteRole.HANDOFF,
            input_path="/tmp/x.json",
            output_path="/tmp/y.json",
            canais=canais or ["discord"],
            discord_webhook_url="https://discord.com/api/webhooks/123/abc",
        )
    )


def test_titulo_carrega_alertname_e_componente() -> None:
    """O título precisa dizer QUAL componente quebrou."""
    agent = _agent()
    classificacao = ClassificacaoOutput(
        dominio=Dominio.KUBERNETES,
        confianca=0.75,
        severidade=Severidade.CRITICAL,
        limpo_id="p1",
        alertname="KubePodCrashLooping",
        componente="alloy-zk85j",
    )
    payload = agent._montar_payload(classificacao, None, TEXTO_ALERTA)
    assert "KubePodCrashLooping" in payload.titulo
    assert "alloy-zk85j" in payload.titulo
    assert payload.titulo.startswith("🔴")


def test_titulo_sem_alerta_continua_util() -> None:
    """Log sem rótulos de alerta não pode ganhar título vazio nem quebrado."""
    agent = _agent()
    classificacao = ClassificacaoOutput(
        dominio=Dominio.AIRFLOW,
        confianca=0.9,
        severidade=Severidade.HIGH,
        limpo_id="p1",
    )
    payload = agent._montar_payload(classificacao, None, "ERROR DAG failed")
    assert "AIRFLOW" in payload.titulo
    assert " — " not in payload.titulo


def test_payload_herda_identidade_para_todos_os_canais() -> None:
    """Slack/Teams/Jira montam a mensagem a partir do payload — herdam daqui."""
    agent = _agent(["slack"])
    classificacao = ClassificacaoOutput(
        dominio=Dominio.KUBERNETES,
        confianca=0.75,
        severidade=Severidade.CRITICAL,
        limpo_id="p1",
        alertname="KubePodCrashLooping",
        componente="alloy-zk85j",
    )
    payload = agent._montar_payload(classificacao, None, TEXTO_ALERTA)
    assert payload.alertname == "KubePodCrashLooping"
    assert payload.componente == "alloy-zk85j"
