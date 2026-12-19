"""
Prompt de execução anexado ao card do incidente.

POR QUE ISTO EXISTE
    O card entregue ao time responde "o que quebrou". Ele não responde "como
    corrigir". Quem recebe — humano ou agente — precisa reabrir o cluster para
    descobrir o próximo comando. Este módulo gera, a partir do próprio payload,
    um prompt curto com o próximo passo executável.

ESCOPO DELIBERADO (decisão de 2026-12-19)
    O prompt contém apenas METADADOS e o resultado da análise: `alertname`,
    `componente`, severidade, causa raiz e ações de diagnóstico. Ele NUNCA
    inclui o texto do incidente/log.

    O motivo é o mesmo que justifica a delimitação `<INCIDENT_LOG>` no
    especialista: o log é dado não confiável. Um prompt que carrega o log cru
    e é depois executado por um LLM transforma "alerta malicioso" em "instrução
    para a IA" — exatamente o vetor que a análise já se protege de sofrer.
    Se algum dia isso mudar, a delimitação precisa vir junto (ver B-25).

O QUE NÃO ESTÁ AQUI
    Codificação em base64 e link de URL: congelado para o futuro (B-25). O
    rodapé é lido por humano; texto claro é auditável, base64 não.

DETERMINISMO
    Mesmo payload => mesmo prompt. Nenhum timestamp entra no texto. É o que
    permite testar igualdade exata e comparar dois incidentes.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # evita import circular: schemas não importa prompt
    from agent_shared.schemas import HandoffPayload

# Limite do Discord para `footer.text`. O total do embed (6000) é conferido
# pelo handoff; aqui só garantimos que o rodapé seja válido por si.
LIMITE_FOOTER = 2048
# O rodapé divide espaço com o resto do embed. Um prompt de 120 chars cobre o
# caso comum (alerta + um comando) sem empurrar o total para o teto.
LIMITE_PROMPT = 120
PREFIXO = "🤖 "


def montar_prompt_execucao(payload: HandoffPayload) -> str:
    """Monta o prompt de execução a partir do payload do incidente.

    Ordem de prioridade do conteúdo, do mais informativo ao mais genérico:
      1. `alertname` + `componente` -> "KubePodCrashLooping em alloy-zk85j"
      2. `causa_raiz` (vem da análise) -> o que fazer, se conhecido
      3. `componente` sozinho -> "alloy-zk85j"
      4. domínio + severidade -> último recurso, ainda útil

    O resultado é curto de propósito. Um prompt longo é cortado no rodapé e
    perde justamente a parte executável (o comando).
    """
    partes: list[str] = []

    alvo = _alvo(payload)
    if alvo:
        partes.append(alvo)

    acao = (payload.solucao_sugerida or "").strip() or (payload.causa_raiz or "").strip()
    if acao:
        partes.append(_resumir(acao, 60))

    if not partes:
        partes.append(f"{payload.dominio.value} {payload.severidade.value}")

    prompt = " · ".join(partes)
    if len(prompt) > LIMITE_PROMPT:
        prompt = prompt[: LIMITE_PROMPT - 1].rstrip() + "…"
    return f"{PREFIXO}{prompt}"


def _alvo(payload: HandoffPayload) -> str:
    """Identifica o objeto do incidente, com o rótulo de alerta quando houver."""
    alertname = (payload.alertname or "").strip()
    componente = (payload.componente or "").strip()
    if alertname and componente:
        return f"{alertname} em {componente}"
    if alertname:
        return alertname
    if componente:
        return componente
    return ""


def _resumir(texto: str, limite: int) -> str:
    """Primeira frase do texto, cortada em `limite`, sem quebrar de linha.

    O rodapé do Discord é uma linha: uma quebra no meio do prompt o torna
    ilegível no cliente. Por isso achatamos o texto antes de cortar.
    """
    primeira = texto.replace("\n", " ").strip()
    for separador in (". ", "; ", " — ", ", "):
        if separador in primeira:
            candidata = primeira.split(separador, 1)[0]
            if 15 <= len(candidata) <= limite:
                primeira = candidata
                break
    if len(primeira) > limite:
        primeira = primeira[: limite - 1].rstrip() + "…"
    return primeira


def texto_embed_footer(payload: HandoffPayload) -> str:
    """Rodapé pronto para `embed.footer.text`, sempre dentro do limite."""
    prompt = montar_prompt_execucao(payload)
    if len(prompt) > LIMITE_FOOTER:
        prompt = prompt[: LIMITE_FOOTER - 1] + "…"
    return prompt
