#!/usr/bin/env python3
"""
Verificação ponta a ponta dos 4 watchers, com os processos reais em paralelo.

Simula o que acontece no PVC: um arquivo bruto entra e os quatro agentes, cada
um em seu processo, devem produzir limpo -> classificação -> análise -> handoff
na ordem correta, sem duplicar trabalho.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
TRABALHO = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/watcher-e2e")

ENTRADA = TRABALHO / "in"
SAIDA = TRABALHO / "out"
ESTADO = TRABALHO / ".state"

AGENTES = ["redator", "triador", "especialista", "handoff"]


class WebhookLocal:
    """Webhook (Google Chat) falso, em thread, que só responde 200 se receber payload."""

    def __init__(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        recebidas: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                tam = int(self.headers.get("Content-Length", 0))
                corpo = json.loads(self.rfile.read(tam) or b"{}")
                recebidas.append(corpo)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                return

        self.porta = _porta_livre()
        self.servidor = ThreadingHTTPServer(("127.0.0.1", self.porta), Handler)
        self.recebidas = recebidas
        threading.Thread(target=self.servidor.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.porta}/services/teste"

    def parar(self) -> None:
        self.servidor.shutdown()
        self.servidor.server_close()


def _porta_livre() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _postar_ingest(porta: int, rota: str, corpo: bytes, content_type: str, token: str) -> int:
    import urllib.request

    req = urllib.request.Request(
        f"http://127.0.0.1:{porta}{rota}",
        data=corpo,
        method="POST",
        headers={"Content-Type": content_type, "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def ambiente(agente: str, porta: int, webhook: str) -> dict:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": os.pathsep.join(
                [
                    str(RAIZ / "shared" / "src"),
                    str(RAIZ / "agents" / agente / "src"),
                ]
            ),
            "INPUT_PATH": str(ENTRADA),
            "OUTPUT_PATH": str(SAIDA),
            "STATE_PATH": str(ESTADO),
            "HEALTH_PORT": str(porta),
            "CANAIS": "google_chat",
            "GOOGLE_CHAT_WEBHOOK_URL": webhook,
            "USAR_LLM": "false",
            "PYTHONUNBUFFERED": "1",
        }
    )
    return env


def esperar(condicao, descricao: str, limite: float = 30.0) -> None:
    inicio = time.monotonic()
    while time.monotonic() - inicio < limite:
        if condicao():
            print(f"  ok: {descricao} ({time.monotonic() - inicio:.1f}s)")
            return
        time.sleep(0.4)
    raise SystemExit(f"TIMEOUT aguardando: {descricao}")


def main() -> int:
    shutil.rmtree(TRABALHO, ignore_errors=True)
    for d in (ENTRADA, SAIDA, ESTADO):
        d.mkdir(parents=True)

    webhook = WebhookLocal()
    procs = []
    for i, agente in enumerate(AGENTES):
        with open(TRABALHO / f"{agente}.log", "w", encoding="utf-8") as log:
            procs.append(
                subprocess.Popen(
                    [sys.executable, str(RAIZ / "agents" / agente / "watcher.py")],
                    env=ambiente(agente, 8090 + i, webhook.url),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            )
    print(f"watchers iniciados: {[p.pid for p in procs]}")

    # Ingest HTTP real: é a porta de entrada do produto no cluster. Fica em
    # processo separado (`python -m redator.ingest`) e escreve em ENTRADA.
    token_ingest = "token-e2e"
    porta_ingest = 8094
    env_ingest = dict(os.environ)
    env_ingest.update(
        {
            "PYTHONPATH": os.pathsep.join(
                [str(RAIZ / "shared" / "src"), str(RAIZ / "agents" / "redator" / "src")]
            ),
            "INPUT_PATH": str(ENTRADA),
            "INGEST_PORT": str(porta_ingest),
            "INGEST_HOST": "127.0.0.1",
            "INGEST_AUTH_TOKEN": token_ingest,
            "PYTHONUNBUFFERED": "1",
        }
    )
    with open(TRABALHO / "ingest.log", "w", encoding="utf-8") as log_ingest:
        proc_ingest = subprocess.Popen(
            [sys.executable, "-m", "redator.ingest"],
            env=env_ingest,
            stdout=log_ingest,
            stderr=subprocess.STDOUT,
        )
    procs.append(proc_ingest)
    print(f"ingest iniciado: {proc_ingest.pid}")

    try:
        esperar(lambda: all(_health(p) for p in (8090, 8091, 8092, 8093)), "4 endpoints /health")
        esperar(lambda: _health(porta_ingest), "ingest /health")

        # Percurso novo: entra por HTTP, não por arquivo escrito à mão.
        status = _postar_ingest(
            porta_ingest,
            "/ingest",
            b"ERROR - senha=segredo123 token=abc456\n"
            b"DAG exemplo_dag task task1 failed\n"
            b"Scheduler heartbeat missed\n",
            "text/plain",
            token_ingest,
        )
        assert status == 202, f"ingest respondeu {status}, esperado 202"

        # O ingest nomeia com timestamp + sufixo aleatório: descobre o arquivo.
        def _brutos_http() -> list[Path]:
            return sorted(ENTRADA.glob("bruto_http_*.txt"))

        esperar(lambda: len(_brutos_http()) == 1, "arquivo bruto criado pelo ingest")
        nome_bruto = _brutos_http()[0].name
        assert "segredo123" in _brutos_http()[0].read_text(), (
            "o bruto escrito pelo ingest deve preservar o conteúdo original "
            "(a redação é responsabilidade do Redator)"
        )

        classif = SAIDA / f"{nome_bruto.removesuffix('.txt')}_limpo.classificacao.json"
        analise = SAIDA / f"{nome_bruto.removesuffix('.txt')}_limpo.classificacao.analise.json"
        handoff = SAIDA / f"{nome_bruto.removesuffix('.txt')}_limpo.classificacao.handoff.json"
        limpo_path = SAIDA / f"{nome_bruto.removesuffix('.txt')}_limpo.txt"

        esperar(classif.exists, "classificação gerada")
        esperar(analise.exists, "análise do especialista gerada")
        esperar(handoff.exists, "handoff gerado")

        limpo = limpo_path.read_text()
        assert "segredo123" not in limpo and "abc456" not in limpo, "segredos não redatados"

        payload = json.loads(handoff.read_text())
        assert payload.get("causa_raiz"), "handoff saiu SEM causa raiz (ordem quebrada)"
        assert payload.get("solucao_sugerida"), "handoff saiu sem solução"

        # O teste antigo só verificava artefato em disco e passava verde mesmo
        # com ZERO entregas. Aqui exigimos que o webhook tenha recebido.
        esperar(lambda: len(webhook.recebidas) >= 1, "mensagem entregue ao webhook")
        enviado = json.dumps(webhook.recebidas[0])
        assert "airflow" in enviado.lower(), "payload entregue não descreve o incidente"
        assert "exemplo_dag" in enviado, "conteúdo sanitizado do log não chegou ao webhook"
        assert "segredo123" not in enviado and "abc456" not in enviado, "segredo vazou no webhook"
        assert "conteúdo não disponível" not in payload.get("descricao", ""), (
            "handoff não carregou conteúdo limpo do record sidecar"
        )

        # S-02 (fase 1.2): o bruto, com o segredo original, é APAGADO depois do
        # limpo publicado. O segredo não pode sobreviver em /data/in.
        esperar(lambda: not _brutos_http(), "bruto apagado após redação (S-02)")
        assert not any("segredo123" in p.read_text() for p in ENTRADA.glob("*") if p.is_file()), (
            "segredo ainda legível em /data/in (S-02)"
        )

        # Auth: sem o Bearer o ingest precisa recusar (401), senão qualquer um
        # no cluster injeta incidentes.
        try:
            _postar_ingest(porta_ingest, "/ingest", b"x", "text/plain", "token-errado")
            raise SystemExit("ingest aceitou token inválido")
        except Exception as e:  # noqa: BLE001 - HTTPError é o sucesso esperado
            assert "401" in str(e), f"esperado HTTP 401, obtido: {e}"
        print("  ok: ingest recusa token inválido (401)")

        # Idempotência: nada deve ser reprocessado nas próximas varreduras.
        antes = {p.name: p.stat().st_mtime_ns for p in SAIDA.glob("*.json")}
        time.sleep(6)
        depois = {p.name: p.stat().st_mtime_ns for p in SAIDA.glob("*.json")}
        assert antes == depois, "algum arquivo foi reprocessado (mtime mudou)"

        mano = json.loads((ESTADO / "processed-handoff.json").read_text())["chaves"]
        assert len(mano) == 1, f"handoff deveria ter 1 chave, tem {len(mano)}"

        print("\n=== E2E OK ===")
        print("causa_raiz:", payload["causa_raiz"])
        print("dominio:", payload["dominio"], "| severidade:", payload["severidade"])
        return 0
    finally:
        webhook.parar()
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


def _health(porta: int) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{porta}/health", timeout=2) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001 - probe de porta livre
        return False


if __name__ == "__main__":
    sys.exit(main())
