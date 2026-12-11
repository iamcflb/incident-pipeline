"""
Testes do receiver HTTP de ingestão (Alertmanager + webhook genérico).
"""
import json
import urllib.error
import urllib.request

import pytest

from redator.ingest import iniciar_ingest_server


def _post(
    url: str,
    body: bytes,
    content_type: str = "application/json",
    token: str | None = None,
) -> tuple[int, dict]:
    headers = {"Content-Type": content_type}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


class TestIngestHttp:
    """Valida endpoints /health, /ingest e /alerts/alertmanager."""

    @pytest.fixture
    def server(self, tmp_path):
        srv = iniciar_ingest_server(
            in_dir=tmp_path,
            host="127.0.0.1",
            port=0,
            auth_token="segredo-ingest",
            max_bytes=4096,
        )
        porta = srv.server_address[1]
        yield f"http://127.0.0.1:{porta}", tmp_path
        srv.shutdown()
        srv.server_close()

    def test_health_responde_200(self, server):
        base_url, _ = server
        with urllib.request.urlopen(f"{base_url}/health", timeout=5) as resp:
            assert resp.status == 200
            dados = json.loads(resp.read().decode("utf-8"))
            assert dados["status"] == "ok"

    def test_rejeita_sem_token_com_401(self, server):
        base_url, _ = server
        status, _ = _post(f"{base_url}/ingest", b"ERROR pod failed", "text/plain", token=None)
        assert status == 401

    def test_rejeita_payload_acima_do_limite_com_413(self, server):
        base_url, _ = server
        status, _ = _post(
            f"{base_url}/ingest",
            b"A" * 5000,
            "text/plain",
            token="segredo-ingest",
        )
        assert status == 413

    def test_ingest_text_plain_grava_bruto_atomico(self, server):
        base_url, in_dir = server
        status, dados = _post(
            f"{base_url}/ingest",
            b"ERROR Airflow DAG failed scheduler",
            "text/plain",
            token="segredo-ingest",
        )
        assert status == 202
        alvo = in_dir / dados["file"]
        assert alvo.exists()
        assert alvo.name.startswith("bruto_")
        assert "Airflow DAG failed" in alvo.read_text(encoding="utf-8")
        assert list(in_dir.glob("*.tmp")) == []

    def test_ingest_alertmanager_converte_alertas_em_bruto(self, server):
        base_url, in_dir = server
        payload = {
            "status": "firing",
            "receiver": "incident-pipeline",
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubePodCrashLooping",
                        "namespace": "data",
                        "severity": "critical",
                    },
                    "annotations": {
                        "summary": "Pod worker-0 em CrashLoopBackOff",
                        "description": "Reiniciou 5 vezes em 10m",
                    },
                }
            ],
        }
        status, dados = _post(
            f"{base_url}/alerts/alertmanager",
            json.dumps(payload).encode("utf-8"),
            token="segredo-ingest",
        )
        assert status == 202
        assert dados["alerts"] == 1
        conteudo = (in_dir / dados["file"]).read_text(encoding="utf-8")
        assert "KubePodCrashLooping" in conteudo
        assert "CrashLoopBackOff" in conteudo

    def test_alertmanager_aceita_status_dict_api_v2(self, server):
        """Aceita formato /api/v2/alerts onde alert.status é dict {'state': 'active'}."""
        base_url, in_dir = server
        payload = {
            "status": "firing",
            "alerts": [
                {
                    "status": {"state": "active", "inhibitedBy": [], "silencedBy": []},
                    "labels": {"alertname": "TargetDown", "severity": "warning"},
                    "annotations": {"summary": "Alvo indisponível"},
                }
            ],
        }
        status, dados = _post(
            f"{base_url}/alerts/alertmanager",
            json.dumps(payload).encode("utf-8"),
            token="segredo-ingest",
        )
        assert status == 202
        conteudo = (in_dir / dados["file"]).read_text(encoding="utf-8")
        assert "[FIRING] TargetDown" in conteudo
