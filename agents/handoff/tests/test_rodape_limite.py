"""
O rodapé do prompt não pode derrubar a notificação inteira.

O Discord recusa o POST com erro 50035 quando a soma de
title+description+fields+footer passa de 6000 caracteres. O modo de falha é
violento: não degrada o card, **apaga o aviso**. Num pipeline de incidente isso
significa perder o alerta justamente quando o embed está cheio — ou seja, num
incidente grande.

Por isso o rodapé é condicional: entra se couber, é omitido (com log) se não.
"""
from unittest.mock import Mock, patch

import pytest
from agent_shared.schemas import (
    AgenteRole,
    AnaliseEspecialistaOutput,
    ClassificacaoOutput,
    Dominio,
    HandoffConfig,
    Severidade,
)

from handoff.main import LIMITE_TEXTO_EMBED, HandoffAgent, _soma_texto_embed


@pytest.fixture
def agent() -> HandoffAgent:
    return HandoffAgent(
        HandoffConfig(
            role=AgenteRole.HANDOFF,
            input_path="/tmp/x.json",
            output_path="/tmp/y.json",
            canais=["discord"],
            discord_webhook_url="https://discord.com/api/webhooks/123/abc",
        )
    )


def _payload(agent: HandoffAgent, tamanho_descricao: int = 0, analise_floreada=False, **kwargs):
    classificacao = ClassificacaoOutput(
        dominio=Dominio.KUBERNETES,
        confianca=0.75,
        severidade=Severidade.CRITICAL,
        limpo_id="p1",
        **kwargs,
    )
    # Para encher o embed de verdade é preciso uma análise: são os campos dela
    # (causa raiz, solução, ações) que ocupam os 3000 chars que faltam para o
    # teto de 6000. Sem análise, mesmo com descrição máxima o card cabe.
    analise = None
    if analise_floreada:
        analise = AnaliseEspecialistaOutput(
            causa_raiz="c" * 1000,
            solucao_sugerida="s" * 1000,
            acoes_imediatas=["a" * 400, "b" * 400],
            origem_analise="llm",
        )
    payload = agent._montar_payload(classificacao, analise, "ERROR conteudo")
    if tamanho_descricao:
        payload.descricao = "x" * tamanho_descricao
    return payload


def test_soma_texto_conta_footer_e_campos() -> None:
    embed = {
        "title": "abc",
        "description": "de",
        "footer": {"text": "fgh"},
        "fields": [{"name": "n", "value": "vv"}],
    }
    assert _soma_texto_embed(embed) == 3 + 2 + 3 + 1 + 2


def test_rodape_entra_quando_cabe(agent) -> None:
    payload = _payload(agent, alertname="KubePodCrashLooping", componente="alloy-zk85j")
    capturado: dict = {}

    def fake_post(url, json_body, timeout=10, **kwargs):
        capturado["body"] = json_body
        r = Mock()
        r.status_code = 204
        r.text = ""
        return r

    with patch("handoff.http_client.post_webhook", side_effect=fake_post):
        agent._enviar_discord(payload)

    rodape = capturado["body"]["embeds"][0].get("footer", {}).get("text")
    assert rodape is not None, "o rodapé deveria ter entrado num embed pequeno"
    assert "KubePodCrashLooping" in rodape


def test_rodape_omitido_quando_embed_esta_cheio(agent, caplog) -> None:
    """Embed no limite: o card sai SEM rodapé, nunca é rejeitado."""
    payload = _payload(
        agent,
        tamanho_descricao=3900,
        analise_floreada=True,
        alertname="KubePodCrashLooping",
        componente="alloy-zk85j",
    )
    capturado: dict = {}

    def fake_post(url, json_body, timeout=10, **kwargs):
        capturado["body"] = json_body
        r = Mock()
        r.status_code = 204
        r.text = ""
        return r

    with patch("handoff.http_client.post_webhook", side_effect=fake_post):
        agent._enviar_discord(payload)

    embed = capturado["body"]["embeds"][0]
    assert "footer" not in embed, "rodapé não caberia e deveria ter sido omitido"
    assert _soma_texto_embed(embed) <= LIMITE_TEXTO_EMBED
    # A notificação em si continua completa.
    assert embed["title"]
    assert embed["description"]


def test_embed_nunca_passa_do_limite(agent) -> None:
    """Invariante: o embed enviado sempre cabe no que o Discord aceita."""
    payload = _payload(
        agent,
        tamanho_descricao=5000,
        analise_floreada=True,
        alertname="X" * 300,
        componente="y" * 300,
    )
    capturado: dict = {}

    def fake_post(url, json_body, timeout=10, **kwargs):
        capturado["body"] = json_body
        r = Mock()
        r.status_code = 204
        r.text = ""
        return r

    with patch("handoff.http_client.post_webhook", side_effect=fake_post):
        agent._enviar_discord(payload)

    assert _soma_texto_embed(capturado["body"]["embeds"][0]) <= LIMITE_TEXTO_EMBED
