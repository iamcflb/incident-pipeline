"""
Testes de segurança do Agente Handoff (HTML/XSS escaping e validação de URLs).
"""
from unittest.mock import MagicMock, Mock, patch

from agent_shared.schemas import (
    AgenteRole,
    ClassificacaoOutput,
    Dominio,
    HandoffConfig,
    HandoffPayload,
    Severidade,
)

from handoff.main import HandoffAgent


class TestHandoffSeguranca:
    """Garante que conteúdo vindo de logs ou LLM não injeta HTML nem links inseguros."""

    def _agent(self, canais: list[str]) -> HandoffAgent:
        return HandoffAgent(
            HandoffConfig(
                role=AgenteRole.HANDOFF,
                input_path="/tmp/x.json",
                output_path="/tmp/y.json",
                canais=canais,  # type: ignore[arg-type]
                google_chat_webhook_url="https://chat.example/hook",
            )
        )

    def test_email_escapa_html_em_titulo_e_descricao(self, monkeypatch):
        """Conteúdo malicioso no log não pode fechar </pre> ou injetar <script> no e-mail."""
        monkeypatch.setenv("SMTP_HOST", "smtp.example")
        monkeypatch.setenv("SMTP_PORT", "587")
        monkeypatch.setenv("SMTP_USER", "user")
        monkeypatch.setenv("SMTP_PASS", "pass")
        monkeypatch.setenv("EMAIL_FROM", "bot@example")
        monkeypatch.setenv("EMAIL_TO", "oncall@example")

        agent = self._agent(["email"])
        payload = agent._montar_payload(
            ClassificacaoOutput(
                dominio=Dominio.NETWORK,
                confianca=0.9,
                severidade=Severidade.HIGH,
                limpo_id="sec-1",
            ),
            None,
            '</pre><script>alert("xss")</script>',
        )

        with patch("smtplib.SMTP") as mock_smtp:
            server = MagicMock()
            mock_smtp.return_value.__enter__.return_value = server

            resultado = agent._enviar_email(payload)

        assert resultado["status"] == "success"
        msg = server.send_message.call_args.args[0]
        corpo = msg.get_payload()[0].get_payload(decode=True).decode("utf-8")
        assert "<script>" not in corpo
        assert "&lt;script&gt;" in corpo
        assert "&lt;/pre&gt;" in corpo

    def test_google_chat_rejeita_esquema_inseguro_e_escapa_markup(self):
        """Links javascript:/data: não viram <a href=...>; apenas http(s) válidos."""
        agent = self._agent(["google_chat"])
        payload = HandoffPayload(
            titulo="[SECURITY] High",
            descricao="Erro com <a href='https://evil.example'>clique</a>",
            dominio=Dominio.SECURITY,
            severidade=Severidade.HIGH,
            acoes_imediatas=['Rodar <b>check</b>'],
            referencias=[
                "javascript:alert(1)",
                'https://docs.example/runbook?a=1&b="x"',
            ],
        )

        with patch("requests.post") as post:
            post.return_value = Mock(status_code=200)
            resultado = agent._enviar_google_chat(payload)

        assert resultado["status"] == "success"
        secoes = post.call_args.kwargs["json"]["cardsV2"][0]["card"]["sections"]
        por_header = {s["header"]: s["widgets"] for s in secoes}
        texto_diag = "\n".join(w["textParagraph"]["text"] for w in por_header["Diagnóstico SRE"])
        texto_evidencia = por_header["Evidência (log sanitizado)"][0]["textParagraph"]["text"]

        # Evidência e ação escapadas
        assert "&lt;a href=&#x27;https://evil.example&#x27;&gt;" in texto_evidencia
        assert "&lt;b&gt;check&lt;/b&gt;" in texto_diag
        # javascript: não vira âncora clicável
        assert 'href="javascript:' not in texto_diag
        assert "javascript:alert(1)" in texto_diag
        # https válido vira âncora com atributos escapados
        assert '<a href="https://docs.example/runbook?a=1&amp;b=&quot;x&quot;">' in texto_diag
