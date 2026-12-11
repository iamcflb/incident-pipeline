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
import uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MAX_BYTES_DEFAULT = 2 * 1024 * 1024  # 2 MiB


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

    def _responder(self, codigo: int, corpo: dict[str, Any]) -> None:
        dados = json.dumps(corpo, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        self.wfile.write(dados)

    def _autorizado(self) -> bool:
        if not self.auth_token:
            return True
        header = self.headers.get("Authorization", "")
        esperado = f"Bearer {self.auth_token}"
        return hmac.compare_digest(header, esperado)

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

        bruto_bytes = self.rfile.read(tamanho)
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
) -> ThreadingHTTPServer:
    """Cria o servidor HTTP de ingestão (sem iniciar o loop, facilita testes)."""
    handler = type(
        "IngestHandler",
        (_IngestHandler,),
        {
            "in_dir": Path(in_dir),
            "auth_token": auth_token or None,
            "max_bytes": max_bytes,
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
) -> ThreadingHTTPServer:
    """Sobe o servidor de ingestão em thread daemon."""
    servidor = criar_ingest_server(in_dir, host, port, auth_token, max_bytes)
    threading.Thread(target=servidor.serve_forever, name="ingest-http", daemon=True).start()
    return servidor


def main() -> int:
    parser = argparse.ArgumentParser(description="Receiver HTTP de ingestão para /data/in")
    parser.add_argument("--in-dir", default=os.getenv("INPUT_PATH", "/data/in"))
    parser.add_argument("--host", default=os.getenv("INGEST_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("INGEST_PORT", "8081")))
    parser.add_argument("--max-bytes", type=int, default=int(os.getenv("INGEST_MAX_BYTES", str(MAX_BYTES_DEFAULT))))
    args = parser.parse_args()

    servidor = criar_ingest_server(
        in_dir=args.in_dir,
        host=args.host,
        port=args.port,
        auth_token=os.getenv("INGEST_AUTH_TOKEN"),
        max_bytes=args.max_bytes,
    )
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        servidor.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
