"""
Espera pela análise do especialista tem prazo (dead-letter).

Bug medido em 2026-12-19: o handoff devolvia "não processar" para
`ambíguo=true` enquanto não existisse `.analise.json`. Se o especialista
falhasse, travasse numa lease ou estourasse o timeout, o incidente ficava
PENDENTE PARA SEMPRE: sem dead-letter, sem alerta, sem card. O alerta morria
em silêncio no PVC.

O caso concreto que expôs isso: uma lease de pod morto travou o especialista por
minutos; o handoff esperou; nada avisou.

Regra agora: espera até `HANDOFF_ESPERA_ANALISE_SEGUNDOS` (600s). Passado o
prazo, entrega SEM análise e marca isso no card. Perder a causa raiz é ruim;
perder o incidente é pior.
"""
import importlib.util
import json
import time
from pathlib import Path

# O watcher vive em agents/handoff/watcher.py (fora do pacote `handoff`, que é o
# entrypoint do container). Carregado por caminho, como os testes do CLI fazem.
_WATCHER = Path(__file__).resolve().parents[1] / "watcher.py"
_spec = importlib.util.spec_from_file_location("handoff_watcher", _WATCHER)
assert _spec and _spec.loader
watcher = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watcher)


def _classificacao(tmp_path: Path, ambiguo: bool = True, idade_segundos: float = 0.0) -> Path:
    p = tmp_path / "bruto_x_limpo.classificacao.json"
    p.write_text(json.dumps({"dominio": "kubernetes", "ambíguo": ambiguo}), encoding="utf-8")
    if idade_segundos:
        antigo = time.time() - idade_segundos
        import os

        os.utime(p, (antigo, antigo))
    return p


def test_ambiguo_sem_analise_dentro_do_prazo_espera(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HANDOFF_ESPERA_ANALISE_SEGUNDOS", "600")
    p = _classificacao(tmp_path, ambiguo=True, idade_segundos=10)
    assert watcher.deve_processar(p) is False


def test_ambiguo_sem_analise_apos_prazo_entrega(tmp_path, monkeypatch) -> None:
    """O bug: aqui ficava False para sempre."""
    monkeypatch.setenv("HANDOFF_ESPERA_ANALISE_SEGUNDOS", "60")
    p = _classificacao(tmp_path, ambiguo=True, idade_segundos=120)
    assert watcher.deve_processar(p) is True


def test_ambiguo_com_analise_entrega_na_hora(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HANDOFF_ESPERA_ANALISE_SEGUNDOS", "600")
    p = _classificacao(tmp_path, ambiguo=True, idade_segundos=5)
    (tmp_path / "bruto_x_limpo.classificacao.analise.json").write_text("{}", encoding="utf-8")
    assert watcher.deve_processar(p) is True


def test_nao_ambiguo_entrega_imediato(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HANDOFF_ESPERA_ANALISE_SEGUNDOS", "600")
    p = _classificacao(tmp_path, ambiguo=False, idade_segundos=0)
    assert watcher.deve_processar(p) is True


def test_prazo_invalido_nao_desliga_a_espera(tmp_path, monkeypatch, caplog) -> None:
    """Valor inválido no env não pode virar "espera para sempre"."""
    monkeypatch.setenv("HANDOFF_ESPERA_ANALISE_SEGUNDOS", "abc")
    p = _classificacao(tmp_path, ambiguo=True, idade_segundos=700)
    assert watcher.deve_processar(p) is True


def test_prazo_zero_espera_indefinidamente(tmp_path, monkeypatch) -> None:
    """Escotilha explícita para quem quer o comportamento antigo."""
    monkeypatch.setenv("HANDOFF_ESPERA_ANALISE_SEGUNDOS", "0")
    p = _classificacao(tmp_path, ambiguo=True, idade_segundos=99999)
    assert watcher.deve_processar(p) is False


def test_card_avisa_quando_analise_esta_ausente() -> None:
    """O card não pode parecer completo quando falta a análise."""
    from agent_shared.schemas import (
        AgenteRole,
        ClassificacaoOutput,
        Dominio,
        HandoffConfig,
        Severidade,
    )

    from handoff.main import HandoffAgent

    agent = HandoffAgent(
        HandoffConfig(
            role=AgenteRole.HANDOFF,
            input_path="/tmp/x",
            output_path="/tmp/y",
            canais=["discord"],
            discord_webhook_url="https://discord.com/api/webhooks/1/x",
        )
    )
    classificacao = ClassificacaoOutput(
        dominio=Dominio.KUBERNETES,
        confianca=0.4,
        severidade=Severidade.CRITICAL,
        limpo_id="p1",
        ambíguo=True,
        alertname="KubePodCrashLooping",
        componente="alloy-zk85j",
    )
    payload = agent._montar_payload(classificacao, None, "log")
    assert "AUSENTE" in payload.descricao
    assert "prazo" in payload.descricao
