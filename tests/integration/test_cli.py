"""Testes unitários para scripts/incident_pipeline_cli.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

CLI_PATH = Path(__file__).resolve().parents[2] / "scripts" / "incident_pipeline_cli.py"
_SPEC = importlib.util.spec_from_file_location("incident_pipeline_cli", CLI_PATH)
assert _SPEC and _SPEC.loader
cli = importlib.util.module_from_spec(_SPEC)
sys.modules["incident_pipeline_cli"] = cli
_SPEC.loader.exec_module(cli)


def test_test_llm_endpoint_classifica_403_management_key() -> None:
    with patch.object(
        cli,
        "_http_request",
        return_value=(403, '{"error":{"message":"Management key does not have permission"}}', 120),
    ):
        res = cli.test_llm_endpoint("https://openrouter.ai/api/v1", "sk-test", "modelo-x")
    assert res.ok is False
    assert "Management key" in res.detail


def test_test_llm_endpoint_200_ok() -> None:
    with patch.object(cli, "_http_request", return_value=(200, '{"choices":[]}', 85)):
        res = cli.test_llm_endpoint("https://openrouter.ai/api/v1", "sk-test", "modelo-x")
    assert res.ok is True
    assert "HTTP 200" in res.detail


def test_set_llm_dry_run_nao_chama_kubectl_e_nao_vaza_chave(capsys, monkeypatch) -> None:
    segredo = "sk-or-v1-SEGREDO-NAO-DEVE-APARECER"
    monkeypatch.setenv("LLM_API_KEY", segredo)
    with (
        patch.object(cli, "_http_request", return_value=(200, "{}", 50)),
        patch.object(cli, "_run_kubectl") as mock_kubectl,
    ):
        rc = cli.main(["set-llm", "--model", "modelo-x", "--dry-run", "--restart"])
    out = capsys.readouterr().out
    assert rc == 0
    assert mock_kubectl.called is False
    assert segredo not in out
    assert "[dry-run]" in out


def test_set_webhook_rejeita_http_sem_flag(monkeypatch) -> None:
    monkeypatch.setenv("WEBHOOK_URL", "http://inseguro.local/hook")
    rc = cli.main(["set-webhook", "--canal", "google-chat", "--dry-run"])
    assert rc == 1


def test_check_sources_valida_alertmanager_loki_e_ingest() -> None:
    with patch.object(cli, "_http_request", return_value=(200, "ready", 12)):
        rc = cli.main(
            [
                "check-sources",
                "--alertmanager-url",
                "http://127.0.0.1:19093",
                "--loki-url",
                "http://127.0.0.1:3100",
                "--ingest-url",
                "http://127.0.0.1:8081",
            ]
        )
    assert rc == 0
