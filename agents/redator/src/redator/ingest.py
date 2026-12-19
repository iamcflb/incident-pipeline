"""
Receiver HTTP leve para ingestão de incidentes em `/data/in`.

Substitui o `kubectl exec` manual aceitando:
- `POST /ingest` (text/plain ou JSON `{"content": "...", "source": "..."}`)
- `POST /alerts/alertmanager` (webhook padrão do Prometheus Alertmanager)
- `GET /health`

Escreve cada evento como `bruto_*.txt` de forma atômica (`mkstemp` + `os.replace`)
para que o watcher do Redator processe sem truncamento. Usa apenas stdlib.
"""
import argparse
import hmac
import json
import os
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MAX_BYTES_DEFAULT = 2 * 1024 * 1024  # 2 MiB

# B-29: rate limit padrão FORA do ambiente local. O handler sempre teve a
# lógica (janela fixa por IP, 429), mas o `main()` nunca ligava — o processo
# real rodava com `rate_max=0` ("sem limite", estado que o próprio código
# diz valer só em local). Agora o default fora de local é protegido; dev e
# testes locais não pagam o imposto.
RATE_MAX_PADRAO_NAO_LOCAL = 120
RATE_JANELA_PADRAO = 60.0


def resolver_rate_limit(
    ambiente: str,
    rate_max_env: str | None = None,
    rate_janela_env: str | None = None,
) -> tuple[int, float] | None:
    """
    Decide o rate limit do ingest (B-29) a partir do ambiente e das envs
    `INGEST_RATE_MAX` / `INGEST_RATE_WINDOW`.

    - `local` sem env: sem limite (dev, compose e testes não mudam).
    - fora de `local` sem env: `(120, 60.0)` — protegido por padrão.
    - env explícita vence o default; `INGEST_RATE_MAX=0` desliga em qualquer
      ambiente (escolha explícita do operador, análoga ao `INGEST_ENV=local`).
    - `max > 0` exige janela `> 0` (a janela fixa divide por zero senão).
    """
    ambiente = ambiente or "local"
    max_bruto = rate_max_env if rate_max_env is not None else os.getenv("INGEST_RATE_MAX")
    janela_bruta = (
        rate_janela_env if rate_janela_env is not None else os.getenv("INGEST_RATE_WINDOW")
    )

    if max_bruto is None or not max_bruto.strip():
        if ambiente == "local":
            return None
        return (RATE_MAX_PADRAO_NAO_LOCAL, RATE_JANELA_PADRAO)

    try:
        maximo = int(max_bruto)
    except ValueError as e:
        raise ValueError(f"INGEST_RATE_MAX inválido: '{max_bruto}'") from e

    janela = RATE_JANELA_PADRAO
    if janela_bruta is not None and janela_bruta.strip():
        try:
            janela = float(janela_bruta)
        except ValueError as e:
            raise ValueError(f"INGEST_RATE_WINDOW inválido: '{janela_bruta}'") from e

    if maximo > 0 and janela <= 0:
        raise ValueError("INGEST_RATE_WINDOW deve ser > 0 quando INGEST_RATE_MAX > 0")
    if maximo <= 0:
        return None
    return (maximo, janela)


def formatar_alertmanager(payload: dict[str, Any]) -> tuple[str, int]:
    """Converte webhook JSON do Alertmanager em texto estruturado para o pipeline."""
    alerts = payload.get("alerts")
    if not isinstance(alerts, list) or not alerts:
        raise ValueError("payload Alertmanager sem lista 'alerts'")

    linhas = [
        f"ALERTMANAGER status={payload.get('status', 'firing')} "
        f"receiver={payload.get('receiver', 'default')}",
    ]
    for alerta in alerts:
        if not isinstance(alerta, dict):
            continue
        raw_labels = alerta.get("labels")
        labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
        raw_annotations = alerta.get("annotations")
        annotations: dict[str, Any] = (
            raw_annotations if isinstance(raw_annotations, dict) else {}
        )
        nome = labels.get("alertname", "unknown")
        sev = labels.get("severity", "warning")
        raw_status = alerta.get("status", payload.get("status", "firing"))
        if isinstance(raw_status, dict):
            estado = str(raw_status.get("state", "firing"))
            status = "firing" if estado == "active" else estado
        else:
            status = str(raw_status)
        resumo = annotations.get("summary") or annotations.get("description") or ""
        pares_labels = " ".join(f"{k}={v}" for k, v in sorted(labels.items()))
        linhas.append(f"[{status.upper()}] {nome} severity={sev} {pares_labels}")
        if resumo:
            linhas.append(f"  summary: {resumo}")
        desc = annotations.get("description")
        if desc and desc != resumo:
            linhas.append(f"  description: {desc}")

    return "\n".join(linhas) + "\n", len(alerts)


def gravar_bruto_atomico(diretorio: str | Path, conteudo: str, prefixo: str = "bruto") -> Path:
    """Grava arquivo `bruto_*.txt` de forma atômica no diretório de entrada."""
    alvo_dir = Path(diretorio)
    alvo_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    nome = f"{prefixo}_{ts}_{uuid.uuid4().hex[:8]}.txt"
    destino = alvo_dir / nome

    fd, tmp = tempfile.mkstemp(dir=str(alvo_dir), prefix=f".{nome}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(conteudo)
        os.replace(tmp, destino)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return destino


class _IngestHandler(BaseHTTPRequestHandler):
    in_dir: Path = Path("/data/in")
    auth_token: str | None = None
    max_bytes: int = MAX_BYTES_DEFAULT
    rate_max: int = 0  # 0 = sem limite (só permitido em ambiente local)
    rate_janela: float = 0.0
    timeout_leitura: float = 10.0
    _rate_ochaves: dict = {}

    def _responder(self, codigo: int, corpo: dict[str, Any]) -> None:
        dados = json.dumps(corpo, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        self.wfile.write(dados)

    def _rate_ok(self) -> bool:
        """Janela fixa por IP (1.4.3). IP de pod é efêmero — o limite é por
        sobrecarga, não por identidade; autenticação é a barreira real."""
        if self.rate_max <= 0:
            return True
        agora = time.monotonic()
        janela = int(agora / self.rate_janela)
        chave = (self.client_address[0], janela)
        contador = self._rate_ochaves.get(chave, 0) + 1
        self._rate_ochaves[chave] = contador
        # Limpeza: janelas anteriores não têm serventia.
        if len(self._rate_ochaves) > 1024:
            for k in [k for k in self._rate_ochaves if k[1] < janela]:
                del self._rate_ochaves[k]
        return bool(contador <= self.rate_max)

    def _autorizado(self) -> bool:
        """Bearer constante-comparado (S-04). Vazio = autorizado só em local."""
        if not self.auth_token:
            return True
        header = str(self.headers.get("Authorization", ""))
        esperado = f"Bearer {self.auth_token}"
        return bool(hmac.compare_digest(header, esperado))

    def _ler_corpo_limitado(self, tamanho: int) -> bytes | None:
        """
        Lê o corpo com timeout e devolve bytes, ou None se o cliente não
        completou o que prometeu (1.4.3b). BaseHTTPRequestHandler não impõe
        timeout de leitura por requisição; um cliente lento prendia a thread
        até o socket expirar (default: sem limite).
        """
        self.connection.settimeout(self.timeout_leitura)
        recebido = b""
        try:
            while len(recebido) < tamanho:
                pedaco = self.rfile.read(min(65536, tamanho - len(recebido)))
                if not pedaco:
                    return None  # cliente fechou sem completar
                recebido += pedaco
        except (TimeoutError, OSError):
            return None
        return recebido

    def do_GET(self) -> None:
        rota = self.path.split("?")[0]
        if rota in ("/health", "/"):
            self._responder(200, {"status": "ok", "agent": "ingest"})
            return
        self._responder(404, {"error": "not_found"})

    def do_POST(self) -> None:
        rota = self.path.split("?")[0]
        if rota not in ("/ingest", "/alerts/alertmanager"):
            self._responder(404, {"error": "not_found"})
            return

        if not self._rate_ok():
            self._responder(429, {"error": "rate limit excedido"})
            return

        if not self._autorizado():
            self._responder(401, {"error": "unauthorized"})
            return

        try:
            tamanho = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._responder(400, {"error": "invalid Content-Length"})
            return

        if tamanho <= 0:
            self._responder(400, {"error": "empty body"})
            return
        if tamanho > self.max_bytes:
            self._responder(413, {"error": "payload too large", "max_bytes": self.max_bytes})
            return

        bruto_bytes = self._ler_corpo_limitado(tamanho)
        if bruto_bytes is None:
            self._responder(408, {"error": "client did not send the full body"})
            return
        try:
            texto_bruto = bruto_bytes.decode("utf-8")
        except UnicodeDecodeError:
            self._responder(400, {"error": "body must be UTF-8"})
            return

        if rota == "/alerts/alertmanager":
            try:
                payload = json.loads(texto_bruto)
                if not isinstance(payload, dict):
                    raise ValueError("JSON root must be object")
                conteudo, qtd = formatar_alertmanager(payload)
            except (json.JSONDecodeError, ValueError) as e:
                self._responder(400, {"error": str(e)})
                return
            destino = gravar_bruto_atomico(self.in_dir, conteudo, prefixo="bruto_am")
            self._responder(202, {"status": "accepted", "alerts": qtd, "file": destino.name})
            return

        # POST /ingest (text/plain ou JSON {"content": "...", "source": "..."})
        content_type = self.headers.get("Content-Type", "").lower()
        if "application/json" in content_type:
            try:
                obj = json.loads(texto_bruto)
                if not isinstance(obj, dict) or not obj.get("content"):
                    raise ValueError("JSON precisa do campo 'content'")
                fonte = str(obj.get("source", "http"))
                conteudo = f"source={fonte}\n{obj['content']}"
            except (json.JSONDecodeError, ValueError) as e:
                self._responder(400, {"error": str(e)})
                return
        else:
            conteudo = texto_bruto

        destino = gravar_bruto_atomico(self.in_dir, conteudo, prefixo="bruto_http")
        self._responder(202, {"status": "accepted", "file": destino.name})

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def criar_ingest_server(
    in_dir: str | Path,
    host: str = "0.0.0.0",
    port: int = 8081,
    auth_token: str | None = None,
    max_bytes: int = MAX_BYTES_DEFAULT,
    ambiente: str | None = None,
    rate_limit: tuple[int, float] | None = None,
    timeout_leitura: float | None = None,
) -> ThreadingHTTPServer:
    """
    Cria o servidor HTTP de ingestão (sem iniciar o loop, facilita testes).

    Fail-closed (S-04, fase 1.4.1 do plano de segurança): fora de ambiente
    `local`, exigir `auth_token` configurado — um ingest aberto em hml/prod é
    um endpoint público que grava em `/data/in`, que o Redator lê e redata.
    Levantar aqui mata o pod no boot (a probe de readiness nunca passa), que é
    exatamente o comportamento que o plano pede.

    Args:
        ambiente: "local", "hml" ou "prod" (default: INGEST_ENV, senão "local").
        rate_limit: (max_requests, janela_segundos). None = sem limite; em
            produção vem de `resolver_rate_limit` (B-29: fora de local o
            default é 120 req/60s por IP, desligável com INGEST_RATE_MAX=0).
        timeout_leitura: segundos para o cliente completar o corpo prometido.
    """
    ambiente = ambiente or os.getenv("INGEST_ENV", "local")
    if ambiente != "local" and not auth_token:
        raise RuntimeError(
            f"INGEST_AUTH_TOKEN ausente em ambiente '{ambiente}': o ingest "
            "recusa subir aberto (fail-closed, S-04). Defina o secret ou rode "
            "com INGEST_ENV=local."
        )

    handler = type(
        "IngestHandler",
        (_IngestHandler,),
        {
            "in_dir": Path(in_dir),
            "auth_token": auth_token or None,
            "max_bytes": max_bytes,
            "rate_max": rate_limit[0] if rate_limit else 0,
            "rate_janela": rate_limit[1] if rate_limit else 0.0,
            "_rate_ochaves": {},
            "timeout_leitura": timeout_leitura or 10.0,
        },
    )
    servidor = ThreadingHTTPServer((host, port), handler)
    servidor.daemon_threads = True
    return servidor


def iniciar_ingest_server(
    in_dir: str | Path,
    host: str = "0.0.0.0",
    port: int = 8081,
    auth_token: str | None = None,
    max_bytes: int = MAX_BYTES_DEFAULT,
    ambiente: str | None = None,
    rate_limit: tuple[int, float] | None = None,
    timeout_leitura: float | None = None,
) -> ThreadingHTTPServer:
    """Sobe o servidor de ingestão em thread daemon."""
    servidor = criar_ingest_server(
        in_dir, host, port, auth_token, max_bytes, ambiente, rate_limit, timeout_leitura
    )
    threading.Thread(target=servidor.serve_forever, name="ingest-http", daemon=True).start()
    return servidor


def main() -> int:
    parser = argparse.ArgumentParser(description="Receiver HTTP de ingestão para /data/in")
    parser.add_argument("--in-dir", default=os.getenv("INPUT_PATH", "/data/in"))
    parser.add_argument("--host", default=os.getenv("INGEST_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("INGEST_PORT", "8081")))
    parser.add_argument("--max-bytes", type=int, default=int(os.getenv("INGEST_MAX_BYTES", str(MAX_BYTES_DEFAULT))))
    args = parser.parse_args()

    # B-29: o default agora depende do ambiente — fora de `local`, sem env
    # explícita, o rate limit (120 req/60s por IP) vem LIGADO. O fio estava
    # solto: o handler sempre teve a lógica (429), mas o processo real rodava
    # com `rate_max=0`. O fail-closed do token (S-04) segue no criar.
    ambiente = os.getenv("INGEST_ENV", "local")
    rate = resolver_rate_limit(ambiente)

    servidor = criar_ingest_server(
        in_dir=args.in_dir,
        host=args.host,
        port=args.port,
        auth_token=os.getenv("INGEST_AUTH_TOKEN"),
        max_bytes=args.max_bytes,
        ambiente=ambiente,
        rate_limit=rate,
    )
    if rate:
        print(f"ingest: rate limit {rate[0]} req / {rate[1]:.0f}s por IP", flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        servidor.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
