"""Testes unitários para scripts/incident_pipeline_cli.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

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
        rc = cli.main(
            ["set-llm", "--model", "modelo-x", "--base-url", "https://llm.example/v1", "--dry-run", "--restart"]
        )
    out = capsys.readouterr().out
    assert rc == 0
    assert mock_kubectl.called is False
    assert segredo not in out
    assert "[dry-run]" in out


def test_set_llm_exige_base_url_e_modelo() -> None:
    """Sem default embutido: um provedor errado gravado em silêncio é pior que
    um erro de uso."""
    import pytest

    with pytest.raises(SystemExit):
        cli.main(["set-llm", "--model", "x"])
    with pytest.raises(SystemExit):
        cli.main(["set-llm", "--base-url", "https://llm.example/v1"])


def test_set_llm_grava_modelo_e_url_no_configmap(monkeypatch) -> None:
    """O bug medido: `--model` era usado só no teste e descartado, então o
    agente continuava com o modelo antigo e o CLI dizia [OK]."""
    monkeypatch.setenv("LLM_API_KEY", "sk-teste")
    chamadas: list[list[str]] = []

    def fake_kubectl(_bin, args):
        chamadas.append(args)
        r = Mock()
        r.returncode = 0
        r.stdout = ""
        r.stderr = ""
        return r

    with (
        patch.object(cli, "_http_request", return_value=(200, "{}", 50)),
        patch.object(cli, "_run_kubectl", side_effect=fake_kubectl),
    ):
        rc = cli.main(
            ["set-llm", "--model", "novo-modelo", "--base-url", "https://llm.example/v1", "--skip-test"]
        )
    assert rc == 0
    patches_cm = [a for a in chamadas if "configmap" in a and "patch" in a]
    assert patches_cm, "o ConfigMap precisa receber modelo e URL"
    payload = json.loads(patches_cm[0][patches_cm[0].index("-p") + 1])
    assert payload["data"]["modelo-llm"] == "novo-modelo"
    assert payload["data"]["llm-base-url"] == "https://llm.example/v1"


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
