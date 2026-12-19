"""
Agente Handoff - Implementação principal.

Envia incidentes para:
- Jira (cria issue)
- Slack (posta em canal)
- Email (via SMTP/API)
- Teams (webhook)

Suporta modo mock para desenvolvimento.
"""
import argparse
import html
import smtplib
import sys
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from agent_shared.schemas import (
    AgenteRole,
    AnaliseEspecialistaOutput,
    ClassificacaoOutput,
    Dominio,
    HandoffConfig,
    HandoffPayload,
    PipelineRecord,
    Severidade,
    StatusProcessamento,
)
from agent_shared.utils import (
    atualizar_record_sidecar,
    caminho_record,
    carregar_json,
    salvar_json,
    setup_logging,
)

logger = setup_logging("INFO", "handoff")

# Soma de title + description + fields + footer que o Discord aceita por embed.
# Passar disso faz a API recusar a MENSAGEM INTEIRA (erro 50035), não só o
# rodapé — por isso o prompt de execução é condicional, não obrigatório.
# https://discordjs.guide/legacy/popular-topics/embeds
LIMITE_TEXTO_EMBED = 6000


def _soma_texto_embed(embed: dict[str, Any]) -> int:
    """Conta os caracteres que entram no limite de 6000 do Discord."""
    total = len(str(embed.get("title") or "")) + len(str(embed.get("description") or ""))
    footer = embed.get("footer") or {}
    total += len(str(footer.get("text") or ""))
    for campo in embed.get("fields") or []:
        total += len(str(campo.get("name") or "")) + len(str(campo.get("value") or ""))
    return total


class HandoffNaoEntregue(RuntimeError):
    """Nenhum canal entregou o incidente. Levantar deixa o watcher retentar."""


class HandoffAgent:
    """Agente responsável por enviar incidentes para times."""

    def __init__(self, config: HandoffConfig):
        self.config = config
        self.canais = config.canais
        # Tipos Any: as libs (jira/slack_sdk) são extras opcionais, ausentes
        # na imagem base. Anotar como None fixaria o tipo e quebraria o mypy
        # quando o extra estiver instalado.
        self.jira_client: Any = None
        self.slack_client: Any = None

        self._init_clients()

    def _init_clients(self) -> None:
        """Inicializa clientes para canais configurados."""
        # Jira
        if "jira" in self.canais and self.config.jira_project_key:
            try:
                # Configuração via env vars ou config
                import os

                from jira import JIRA
                jira_url = os.getenv("JIRA_URL")
                jira_user = os.getenv("JIRA_USER")
                jira_token = os.getenv("JIRA_TOKEN")
                if jira_url and jira_user and jira_token:
                    self.jira_client = JIRA(server=jira_url, basic_auth=(jira_user, jira_token))
                    logger.info("Jira client inicializado")
            except ImportError:
                logger.warning("jira package não instalado, Jira desabilitado")
            except Exception as e:
                logger.warning(f"Erro ao inicializar Jira: {e}")

        # Slack
        if "slack" in self.canais and self.config.slack_webhook_url:
            try:
                from slack_sdk.webhook import WebhookClient
                self.slack_client = WebhookClient(self.config.slack_webhook_url)
                logger.info("Slack webhook client inicializado")
            except ImportError:
                logger.warning("slack-sdk não instalado, Slack desabilitado")

    def _montar_payload(
        self,
        classificacao: ClassificacaoOutput,
        analise: AnaliseEspecialistaOutput | None = None,
        conteudo_original: str = ""
    ) -> HandoffPayload:
        """Monta payload rico para envio."""
        # Título baseado em domínio e severidade
        emoji_severidade = {
            Severidade.CRITICAL: "🔴",
            Severidade.HIGH: "🟠",
            Severidade.MEDIUM: "🟡",
            Severidade.LOW: "🟢",
            Severidade.INFO: "🔵",
        }
        emoji = emoji_severidade.get(classificacao.severidade, "⚪")

        # O título carrega a IDENTIDADE do incidente, não só o domínio.
        #
        # Antes era só `[DOMÍNIO] Severidade`: todo alerta saía
        # "🔴 [KUBERNETES] Critical" e o operador não sabia se o que quebrou era
        # um pod, um nó ou o próprio Alertmanager. Com alertname+componente:
        #   "🔴 [KUBERNETES] KubePodCrashLooping: alloy-zk85j"
        identidade = ""
        if classificacao.alertname:
            identidade = classificacao.alertname
            if classificacao.componente:
                identidade = f"{identidade}: {classificacao.componente}"
        elif classificacao.componente:
            identidade = classificacao.componente

        titulo = f"{emoji} [{classificacao.dominio.value.upper()}] {classificacao.severidade.value.title()}"
        if identidade:
            titulo = f"{titulo} — {identidade}"

        # Descrição rica
        descricao_partes = [
            f"**Domínio:** {classificacao.dominio.value}",
            f"**Severidade:** {classificacao.severidade.value}",
            f"**Confiança:** {classificacao.confianca:.0%}",
            "",
            "**Conteúdo do Incidente:**",
            f"```\n{conteudo_original[:2000]}\n```" if conteudo_original else "*(conteúdo não disponível)*",
        ]

        if analise:
            descricao_partes.extend([
                "",
                "**Análise do Especialista:**",
                f"**Causa Raiz:** {analise.causa_raiz}",
                f"**Solução Sugerida:** {analise.solucao_sugerida}",
            ])
            if analise.acoes_imediatas:
                descricao_partes.append("**Ações Imediatas:**")
                for acao in analise.acoes_imediatas:
                    descricao_partes.append(f"- {acao}")
            if analise.referencias:
                descricao_partes.append("**Referências/Runbooks:**")
                for ref in analise.referencias:
                    descricao_partes.append(f"- {ref}")
        elif classificacao.ambíguo:
            # Card NÃO pode fingir que a análise existe. O incidente é ambíguo,
            # a análise foi esperada e não veio (especialista falhou/travou/
            # timeout). Dizer isso é mais útil que entregar um card que parece
            # completo — e é o registro de que houve dead-letter por prazo.
            descricao_partes.extend([
                "",
                "**⚠️ Análise do especialista AUSENTE**",
                "O incidente foi marcado como ambíguo e a análise não chegou "
                "dentro do prazo. Entregando sem causa raiz para não perder o alerta.",
            ])

        descricao = "\n".join(descricao_partes)

        # Labels para Jira
        labels = [
            f"dominio:{classificacao.dominio.value}",
            f"severidade:{classificacao.severidade.value}",
            "auto-triado",
        ]
        labels.extend(classificacao.tags)

        # Assignees baseados no domínio (mock)
        assignees_map = {
            Dominio.AIRFLOW: ["team-data-engineering"],
            Dominio.KUBERNETES: ["team-platform", "team-sre"],
            Dominio.HADOOP: ["team-data-engineering", "team-platform"],
            Dominio.SPARK: ["team-data-engineering"],
            Dominio.KAFKA: ["team-platform", "team-data-engineering"],
            Dominio.DATABASE: ["team-dba", "team-platform"],
            Dominio.NETWORK: ["team-network", "team-sre"],
            Dominio.SECURITY: ["team-security", "team-sre"],
        }
        assignees = assignees_map.get(classificacao.dominio, ["team-oncall"])

        return HandoffPayload(
            titulo=titulo,
            descricao=descricao,
            dominio=classificacao.dominio,
            severidade=classificacao.severidade,
            causa_raiz=analise.causa_raiz if analise else None,
            solucao_sugerida=analise.solucao_sugerida if analise else None,
            acoes_imediatas=analise.acoes_imediatas if analise else [],
            origem_analise=analise.origem_analise if analise else None,
            labels=labels,
            assignees=assignees,
            classificacao_id=getattr(classificacao, "limpo_id", None),
            analise_id=getattr(analise, "classificacao_id", None) if analise else None,
            alertname=getattr(classificacao, "alertname", None),
            componente=getattr(classificacao, "componente", None),
        )

    def _enviar_jira(self, payload: HandoffPayload) -> dict:
        """Envia para Jira."""
        if not self.jira_client:
            return {"status": "skipped", "reason": "Jira client não configurado"}

        try:
            issue_dict = {
                "project": {"key": self.config.jira_project_key},
                "summary": payload.titulo,
                "description": payload.descricao,
                "issuetype": {"name": "Task"},
                "labels": payload.labels,
            }

            # Adiciona assignee se usuário existir
            if payload.assignees:
                issue_dict["assignee"] = {"name": payload.assignees[0]}

            issue = self.jira_client.create_issue(fields=issue_dict)
            logger.info(f"Jira issue criado: {issue.key}")

            return {"status": "success", "issue_key": issue.key, "url": f"{self.jira_client.server_url}/browse/{issue.key}"}
        except Exception as e:
            logger.error(f"Erro ao criar Jira issue: {e}")
            return {"status": "error", "error": str(e)}

    def _enviar_slack(self, payload: HandoffPayload) -> dict:
        """Envia para Slack via webhook."""
        if not self.slack_client:
            return {"status": "skipped", "reason": "Slack webhook não configurado"}

        try:
            # Formata para Slack Block Kit
            blocks = [
                {
                    "type": "header",
                    "text": {"type": "plain_text", "text": payload.titulo}
                },
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": payload.descricao[:3000]}
                },
                {
                    "type": "context",
                    "elements": [
                        {"type": "mrkdwn", "text": f"Domínio: {payload.dominio.value} | Severidade: {payload.severidade.value}"}
                    ]
                }
            ]

            response = self.slack_client.send(blocks=blocks)
            if response.status_code == 200:
                logger.info("Mensagem Slack enviada")
                return {"status": "success"}
            else:
                logger.error(f"Erro Slack: {response.status_code} - {response.body}")
                return {"status": "error", "error": response.body}
        except Exception as e:
            logger.error(f"Erro ao enviar Slack: {e}")
            return {"status": "error", "error": str(e)}

    def _enviar_email(self, payload: HandoffPayload) -> dict:
        """Envia por email (SMTP)."""
        import os
        smtp_host = os.getenv("SMTP_HOST")
        smtp_port = int(os.getenv("SMTP_PORT", "587"))
        smtp_user = os.getenv("SMTP_USER")
        smtp_pass = os.getenv("SMTP_PASS")
        email_from = os.getenv("EMAIL_FROM")
        # split de "" devolve [""]; filtrar evita "config completa" com 0 destinatário
        email_to = [e.strip() for e in os.getenv("EMAIL_TO", "").split(",") if e.strip()]

        # Teste explícito de None (o `all([...])` não estreita os tipos para o
        # mypy e deixava passar str | None para o SMTP).
        if not (smtp_host and smtp_user and smtp_pass and email_from and email_to):
            return {"status": "skipped", "reason": "Config SMTP incompleta"}

        try:
            msg = MIMEMultipart()
            msg["From"] = email_from
            msg["To"] = ", ".join(email_to)
            msg["Subject"] = payload.titulo

            # HTML body (escapado para evitar HTML/XSS injection via log)
            titulo_seguro = html.escape(payload.titulo, quote=True)
            descricao_segura = html.escape(payload.descricao, quote=True)
            corpo_html = f"""
            <html>
            <body>
                <h2>{titulo_seguro}</h2>
                <pre>{descricao_segura}</pre>
                <hr>
                <p><small>Automatizado pelo Agent Handoff</small></p>
            </body>
            </html>
            """
            msg.attach(MIMEText(corpo_html, "html"))

            with smtplib.SMTP(smtp_host, smtp_port) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)

            logger.info(f"Email enviado para {email_to}")
            return {"status": "success"}
        except Exception as e:
            logger.error(f"Erro ao enviar email: {e}")
            return {"status": "error", "error": str(e)}

    def _enviar_teams(self, payload: HandoffPayload) -> dict:
        """Envia para Teams via webhook."""
        import os

        teams_webhook = os.getenv("TEAMS_WEBHOOK_URL")

        if not teams_webhook:
            return {"status": "skipped", "reason": "Teams webhook não configurado"}

        try:
            card: dict[str, Any] = {
                "@type": "MessageCard",
                "@context": "http://schema.org/extensions",
                "themeColor": {
                    Severidade.CRITICAL: "FF0000",
                    Severidade.HIGH: "FF8C00",
                    Severidade.MEDIUM: "FFD700",
                    Severidade.LOW: "32CD32",
                    Severidade.INFO: "1E90FF",
                }.get(payload.severidade, "808080"),
                "summary": payload.titulo,
                "sections": [{
                    "activityTitle": payload.titulo,
                    "text": payload.descricao[:3000],
                    "facts": [
                        {"name": "Domínio", "value": payload.dominio.value},
                        {"name": "Severidade", "value": payload.severidade.value},
                    ],
                }]
            }

            from handoff.http_client import post_webhook

            response = post_webhook(teams_webhook, card, timeout=10)
            response.raise_for_status()
            logger.info("Mensagem Teams enviada")
            return {"status": "success"}
        except Exception as e:
            logger.error(f"Erro ao enviar Teams: {e}")
            return {"status": "error", "error": str(e)}

    def _enviar_google_chat(self, payload: HandoffPayload) -> dict:
        """
        Envia para o Google Chat via webhook de entrada.

        O webhook aceita POST com {"text": ...} ou {"cardsV2": [...]}; sucesso é
        HTTP 200 com o Message em JSON. Não há SDK — é só requests, que já é
        dependência deste agente (diferente do Slack, que exigia extra).
        """
        import os

        webhook = os.getenv("GOOGLE_CHAT_WEBHOOK_URL") or self.config.google_chat_webhook_url
        if not webhook:
            return {"status": "skipped", "reason": "GOOGLE_CHAT_WEBHOOK_URL não configurado"}

        # payload.titulo já começa com o emoji da severidade (montado em
        # _montar_payload); repetir aqui produzia "🟠 🟠 [AIRFLOW] High".

        # Chat tem limite de 32.000 bytes por mensagem (conteúdo + cards).
        # Cortamos o texto com folga e deixamos o resto no payload salvo em disco.
        # Google Chat interpreta um subconjunto de HTML em textParagraph; escapar
        # evita injection de markup/links maliciosos vindos do log ou do LLM.
        # Monta card nativo Google Chat Cards v2 (HTML subset seguro, sem Markdown cru nem duplicação)
        def _esc(texto: str) -> str:
            return html.escape(texto, quote=True)

        widgets_resumo: list[dict[str, Any]] = [
            {
                "decoratedText": {
                    "topLabel": "Domínio / Severidade",
                    "text": f"<b>{_esc(payload.dominio.value.upper())}</b> · {_esc(payload.severidade.value.upper())}",
                }
            }
        ]
        if payload.assignees:
            widgets_resumo.append({
                "decoratedText": {
                    "topLabel": "Responsáveis",
                    "text": _esc(", ".join(payload.assignees)),
                }
            })
        if payload.classificacao_id:
            widgets_resumo.append({
                "decoratedText": {
                    "topLabel": "Pipeline ID",
                    "text": _esc(payload.classificacao_id),
                }
            })
        if payload.origem_analise:
            widgets_resumo.append({
                "decoratedText": {
                    "topLabel": "Origem da análise",
                    "text": _esc(payload.origem_analise),
                }
            })

        secoes: list[dict[str, Any]] = [
            {"header": "Resumo", "widgets": widgets_resumo}
        ]

        widgets_diag: list[dict[str, Any]] = []
        if payload.causa_raiz:
            widgets_diag.append({
                "textParagraph": {
                    "text": f"<b>Causa raiz provável</b><br>{_esc(payload.causa_raiz)}"
                }
            })
        if payload.solucao_sugerida:
            widgets_diag.append({
                "textParagraph": {
                    "text": f"<b>Solução sugerida</b><br>{_esc(payload.solucao_sugerida)}"
                }
            })
        if payload.acoes_imediatas:
            itens = "<br>".join(
                f"{idx}. {_esc(a)}"
                for idx, a in enumerate(payload.acoes_imediatas[:10], start=1)
            )
            widgets_diag.append({
                "textParagraph": {"text": f"<b>Ações imediatas</b><br>{itens}"}
            })
        if payload.referencias:
            linhas_ref = []
            for ref in payload.referencias[:5]:
                ref_segura = _esc(ref)
                parsed = urlparse(ref)
                if parsed.scheme in ("http", "https") and parsed.netloc:
                    linhas_ref.append(f'<a href="{ref_segura}">{ref_segura}</a>')
                else:
                    linhas_ref.append(ref_segura)
            widgets_diag.append({
                "textParagraph": {
                    "text": f"<b>Referências</b><br>{'<br>'.join(linhas_ref)}"
                }
            })
        if widgets_diag:
            secoes.append({"header": "Diagnóstico SRE", "widgets": widgets_diag})

        # Extrai apenas o trecho sanitizado (sem repetir headers Markdown) em seção colapsável
        evidencia = payload.descricao
        if "```" in evidencia:
            partes = evidencia.split("```")
            if len(partes) >= 2 and partes[1].strip():
                evidencia = partes[1].strip()
        evidencia_segura = _esc(evidencia[:2500]).replace("\n", "<br>")
        secoes.append({
            "header": "Evidência (log sanitizado)",
            "collapsible": True,
            "uncollapsibleWidgetsCount": 0,
            "widgets": [{"textParagraph": {"text": evidencia_segura}}],
        })

        mensagem: dict[str, Any] = {
            "cardsV2": [{
                "cardId": "incidente",
                "card": {
                    "header": {
                        "title": payload.titulo,
                        "subtitle": (
                            f"{payload.dominio.value} · {payload.severidade.value}"
                        ),
                    },
                    "sections": secoes,
                },
            }]
        }

        try:
            from handoff.http_client import post_webhook

            resposta = post_webhook(webhook, mensagem, timeout=15)
            if resposta.status_code != 200:
                # Webhook do Chat devolve 4xx com corpo explicando o motivo
                # (webhook revogado, sala apagada, payload inválido).
                return {
                    "status": "error",
                    "error": f"HTTP {resposta.status_code}: {resposta.text[:300]}",
                }
            logger.info("Mensagem Google Chat enviada")
            return {"status": "success"}
        except Exception as e:
            logger.error(f"Erro ao enviar Google Chat: {e}")
            return {"status": "error", "error": str(e)}

    def _enviar_discord(self, payload: HandoffPayload) -> dict:
        """
        Envia para Discord via webhook de canal.

        O Discord devolve **204 No Content** em sucesso (o Google Chat devolve
        200), então comparar com 200 daria falso negativo. Usa `embeds`, que é
        o formato rico nativo; o limite é 4096 chars por descrição e 25 fields,
        bem menores que os 32 KB do Chat, por isso o corte é mais agressivo.
        """
        import os

        webhook = os.getenv("DISCORD_WEBHOOK_URL") or self.config.discord_webhook_url
        if not webhook:
            return {"status": "skipped", "reason": "DISCORD_WEBHOOK_URL não configurado"}

        cor_por_severidade = {
            Severidade.CRITICAL: 0xD32F2F,
            Severidade.HIGH: 0xF57C00,
            Severidade.MEDIUM: 0xFBC02D,
            Severidade.LOW: 0x388E3C,
        }

        def _cortar(texto: str, limite: int = 1000) -> str:
            return texto if len(texto) <= limite else texto[: limite - 1] + "…"

        embed: dict[str, Any] = {
            "title": _cortar(payload.titulo, 250),
            "description": _cortar(payload.descricao, 3800),
            "color": cor_por_severidade.get(payload.severidade, 0x9E9E9E),
            "fields": [
                {"name": "Domínio", "value": payload.dominio.value, "inline": True},
                {"name": "Severidade", "value": payload.severidade.value, "inline": True},
            ],
            "timestamp": payload.timestamp_handoff.isoformat(),
        }
        # Identidade do incidente como campo próprio: o título pode ser cortado
        # em 250 chars e o operador precisa ver o alvo sem abrir o alerta.
        if payload.alertname:
            embed["fields"].append(
                {"name": "Alerta", "value": _cortar(payload.alertname, 200), "inline": True}
            )
        if payload.componente:
            embed["fields"].append(
                {"name": "Componente", "value": f"`{_cortar(payload.componente, 200)}`", "inline": True}
            )
        if payload.causa_raiz:
            embed["fields"].append(
                {"name": "Causa raiz", "value": _cortar(payload.causa_raiz, 1000), "inline": False}
            )
        if payload.solucao_sugerida:
            embed["fields"].append(
                {"name": "Solução sugerida", "value": _cortar(payload.solucao_sugerida, 1000), "inline": False}
            )
        if payload.acoes_imediatas:
            acoes = "\n".join(f"• {a}" for a in payload.acoes_imediatas[:6])
            embed["fields"].append(
                {"name": "Ações imediatas", "value": _cortar(acoes, 1000), "inline": False}
            )
        if payload.origem_analise:
            embed["fields"].append(
                {"name": "Origem da análise", "value": _cortar(payload.origem_analise, 200), "inline": True}
            )

        # Orçamento de texto: o Discord recusa a MENSAGEM INTEIRA (50035) se a
        # soma de title+description+fields+footer passar de 6000. O código
        # anterior confiava no limite por campo (description 3800 + fields 1000
        # cada) e isso NÃO fecha a conta: um alerta com análise completa chegou
        # a 7369 chars e teria sido rejeitado por inteiro — perdendo o aviso.
        # Medido em teste (`test_embed_nunca_passa_do_limite`).
        #
        # Aqui o excedente é descontado do texto de maior folga: a descrição.
        from agent_shared.prompt import texto_embed_footer

        rodape = texto_embed_footer(payload)

        excedente = _soma_texto_embed(embed) + len(rodape) - LIMITE_TEXTO_EMBED
        if excedente > 0:
            descricao = embed.get("description") or ""
            sobra = max(0, len(descricao) - excedente - 1)
            embed["description"] = (
                (descricao[:sobra].rstrip() + "\n\n…(truncado para caber no limite do Discord)")
                if sobra > 0
                else ""
            )
            # Se ainda não couber, corta campos do fim (ordem de importância:
            # os últimos são os menos críticos para entender o incidente).
            while _soma_texto_embed(embed) > LIMITE_TEXTO_EMBED and embed.get("fields"):
                embed["fields"].pop()
            if _soma_texto_embed(embed) + len(rodape) > LIMITE_TEXTO_EMBED:
                rodape = ""
                logger.warning(
                    "prompt de execução omitido: embed cheio (%d chars, limite %d)",
                    _soma_texto_embed(embed),
                    LIMITE_TEXTO_EMBED,
                )

        if rodape:
            embed["footer"] = {"text": rodape}

        mensagem: dict[str, Any] = {
            "embeds": [embed],
            # Sem TTS e sem menções: o conteúdo vem de log, não pode pingar
            # @everyone nem cargo.
            "allowed_mentions": {"parse": []},
        }

        try:
            from handoff.http_client import post_webhook

            resposta = post_webhook(webhook, mensagem, timeout=15)
            if resposta.status_code not in (200, 204):
                return {
                    "status": "error",
                    "error": f"HTTP {resposta.status_code}: {resposta.text[:300]}",
                }
            logger.info("Mensagem Discord enviada")
            return {"status": "success"}
        except Exception as e:
            logger.error(f"Erro ao enviar Discord: {e}")
            return {"status": "error", "error": str(e)}

    def processar(
        self,
        arquivo_classificacao: str | Path,
        arquivo_analise: str | Path | None = None
    ) -> dict:
        """
        Processa classificação (+ análise opcional) e envia para canais.

        Args:
            arquivo_classificacao: .classificacao.json ou .record.json
            arquivo_analise: .analise.json (opcional)

        Returns:
            Dict com resultados por canal
        """
        entrada_path = Path(arquivo_classificacao)
        analise_path = Path(arquivo_analise) if arquivo_analise else None

        logger.info(f"Iniciando handoff: {entrada_path}")

        # Carrega classificação e conteúdo.
        record: PipelineRecord | None = None
        if entrada_path.suffix == ".json":
            try:
                record = carregar_json(entrada_path, PipelineRecord)
            except Exception:
                record = None

            # Um record recém-saído do Redator tem classificacao=None. Usar
            # record.classificacao cegamente entregava None ao _montar_payload
            # (AttributeError em .severidade) — por isso o teste é explícito.
            if record is not None and record.classificacao is not None:
                classificacao = record.classificacao
                # O bruto não é persistido (carregaria segredos); só o limpo.
                conteudo = record.limpo.conteudo if record.limpo else (record.bruto.conteudo or "")
                pipeline_id = record.pipeline_id
            else:
                classificacao = carregar_json(entrada_path, ClassificacaoOutput)
                conteudo = ""
                pipeline_id = classificacao.limpo_id
                sidecar_path = caminho_record(entrada_path)
                if sidecar_path.exists():
                    try:
                        sidecar_record = carregar_json(sidecar_path, PipelineRecord)
                        if sidecar_record.limpo:
                            conteudo = sidecar_record.limpo.conteudo
                        if not pipeline_id:
                            pipeline_id = sidecar_record.pipeline_id
                    except Exception:
                        pass
        else:
            raise ValueError("Arquivo deve ser .json")

        # O id de correlação do incidente. Hoje não é propagado para o payload
        # (ver B-03 no backlog); fica no log para rastrear o artefato.
        logger.info(f"handoff pipeline_id={pipeline_id}")

        # Carrega análise se existir
        analise = None
        if analise_path and analise_path.exists():
            analise = carregar_json(analise_path, AnaliseEspecialistaOutput)
        elif record is not None and record.analise:
            analise = record.analise

        # Monta payload
        payload = self._montar_payload(classificacao, analise, conteudo)

        # Salva payload para auditoria
        payload_path = entrada_path.with_name(f"{entrada_path.stem}.handoff.json")
        salvar_json(payload_path, payload)

        # Envia para cada canal
        resultados = {}
        for canal in self.canais:
            logger.info(f"Enviando para {canal}...")
            if canal == "jira":
                resultados["jira"] = self._enviar_jira(payload)
            elif canal == "slack":
                resultados["slack"] = self._enviar_slack(payload)
            elif canal == "email":
                resultados["email"] = self._enviar_email(payload)
            elif canal == "teams":
                resultados["teams"] = self._enviar_teams(payload)
            elif canal == "google_chat":
                resultados["google_chat"] = self._enviar_google_chat(payload)
            elif canal == "discord":
                resultados["discord"] = self._enviar_discord(payload)
            else:
                resultados[canal] = {"status": "skipped", "reason": "Canal não suportado"}

        # Log resumo
        sucessos = [k for k, v in resultados.items() if v.get("status") == "success"]
        falhas = [k for k, v in resultados.items() if v.get("status") == "error"]
        pulados = [k for k, v in resultados.items() if v.get("status") == "skipped"]
        logger.info(
            f"Handoff: {len(sucessos)} sucesso, {len(falhas)} erro, "
            f"{len(pulados)} pulado (de {len(resultados)} canais)"
        )

        # Nenhum canal entregou = o incidente NÃO foi handoffado. Isso precisa
        # levantar, e não retornar dict de erro: o watcher marca o arquivo como
        # processado quando `processar` não levanta, e o incidente morreria em
        # silêncio (sem ticket e sem nova tentativa).
        if not sucessos:
            raise HandoffNaoEntregue(
                f"nenhum canal entregou (falhas={falhas}, pulados={pulados}); "
                f"config ausente ou credenciais inválidas"
            )

        # Atualiza record se existir
        # B-03: record sidecar. Antes salvava em cima do arquivo de entrada e
        # nunca rodava no caminho real (o watcher passa .classificacao.json,
        # e o record vinha de um parse que falhava).
        atualizar_record_sidecar(
            entrada_path,
            status=StatusProcessamento.HANDOFF_SENT,
            handoff=payload,
            metadata={"handoff_resultados": resultados},
        )

        return resultados


def run_handoff(
    arquivo_classificacao: str,
    arquivo_analise: str | None = None,
    config: HandoffConfig | None = None
) -> dict:
    """Função de conveniência para executar o handoff."""
    if config is None:
        config = HandoffConfig(
            role=AgenteRole.HANDOFF,
            input_path=arquivo_classificacao,
            output_path=arquivo_classificacao.replace(".json", ".handoff.json"),
            canais=["slack"]  # Default
        )

    agent = HandoffAgent(config)
    return agent.processar(arquivo_classificacao, arquivo_analise)


def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="Agente Handoff - Envia incidentes para times")
    parser.add_argument("classificacao", help="Arquivo de classificação (.classificacao.json ou .record.json)")
    parser.add_argument("--analise", help="Arquivo de análise (.analise.json)")
    parser.add_argument("--config", help="Arquivo de configuração JSON")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--canais", nargs="+", choices=["jira", "slack", "email", "teams", "google_chat", "discord"],
                        default=["slack"], help="Canais para envio")

    args = parser.parse_args()

    global logger
    logger = setup_logging(args.log_level, "handoff")

    config = None
    if args.config:
        import json
        with open(args.config) as f:
            config_data = json.load(f)
        config = HandoffConfig(**config_data)
    else:
        config = HandoffConfig(
            role=AgenteRole.HANDOFF,
            input_path=args.classificacao,
            output_path=args.classificacao.replace(".json", ".handoff.json"),
            canais=args.canais,
            log_level=args.log_level
        )

    try:
        resultados = run_handoff(args.classificacao, args.analise, config)
        print("✅ Handoff concluído")
        for canal, resultado in resultados.items():
            status = resultado.get("status", "unknown")
            icon = "✅" if status == "success" else "⏭️" if status == "skipped" else "❌"
            print(f"  {icon} {canal}: {status}")
            if status == "error":
                print(f"     Erro: {resultado.get('error')}")
        return 0 if any(r.get("status") == "success" for r in resultados.values()) else 1
    except Exception as e:
        logger.error(f"Falha no handoff: {e}")
        print(f"❌ Erro: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())