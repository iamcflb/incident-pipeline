#!/usr/bin/env python3
"""
incident-pipeline-cli — configuração e validação (preflight) do incident-pipeline.

100% Python stdlib. Valida LLM, webhooks e fontes de logs (Alertmanager, Loki, Ingest)
antes de gravar no Secret do Kubernetes. Nunca imprime tokens ou URLs sensíveis.

Exemplos:
  python3 scripts/incident_pipeline_cli.py --kubectl "microk8s kubectl" doctor
  python3 scripts/incident_pipeline_cli.py --kubectl "microk8s kubectl" set-llm \
      --base-url https://openrouter.ai/api/v1 --model nvidia/nemotron-3-ultra-550b-a55b:free --restart
  python3 scripts/incident_pipeline_cli.py --kubectl "microk8s kubectl" set-webhook \
      --canal google-chat --send-test --restart
  python3 scripts/incident_pipeline_cli.py check-sources \
      --alertmanager-url http://127.0.0.1:19093 --loki-url http://127.0.0.1:3100
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

WEBHOOK_SECRET_KEYS: dict[str, str] = {
    "google-chat": "google-chat-webhook-url",
    "slack": "slack-webhook-url",
    "teams": "teams-webhook-url",
}

KNOWN_SECRET_KEYS: tuple[str, ...] = (
    "openai-api-key",
    "anthropic-api-key",
    "google-chat-webhook-url",
    "slack-webhook-url",
    "teams-webhook-url",
    "ingest-auth-token",
)


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str
    elapsed_ms: int = 0


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, str, int]:
    """Executa requisição HTTP via stdlib e retorna (status_code, body_preview, elapsed_ms)."""
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    req_headers = dict(headers or {})
    if json_body is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    inicio = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            corpo = resp.read(2048).decode("utf-8", errors="replace")
            elapsed = int((time.monotonic() - inicio) * 1000)
            return resp.status, corpo, elapsed
    except urllib.error.HTTPError as err:
        corpo = err.read(2048).decode("utf-8", errors="replace") if err.fp else str(err)
        elapsed = int((time.monotonic() - inicio) * 1000)
        return err.code, corpo, elapsed
    except (urllib.error.URLError, OSError, TimeoutError) as err:
        elapsed = int((time.monotonic() - inicio) * 1000)
        return 0, str(err), elapsed


def test_llm_endpoint(
    base_url: str,
    api_key: str,
    model: str,
    *,
    timeout: float = 20.0,
) -> CheckResult:
    """Valida chave e modelo em endpoint OpenAI-compatible (ex.: OpenRouter, OpenAI, vLLM)."""
    url = base_url.rstrip("/") + "/chat/completions"
    status, corpo, elapsed = _http_request(
        url,
        method="POST",
        headers={"Authorization": f"Bearer {api_key}"},
        json_body={
            "model": model,
            "messages": [{"role": "user", "content": "responda apenas: ok"}],
            "max_tokens": 10,
        },
        timeout=timeout,
    )
    if status == 200:
        return CheckResult("llm", True, f"HTTP 200 ({model})", elapsed)
    if status == 401:
        return CheckResult("llm", False, "HTTP 401 — chave inválida ou revogada", elapsed)
    if status == 403:
        dica = "Management key sem permissão de inferência" if "management" in corpo.lower() else "acesso negado"
        return CheckResult("llm", False, f"HTTP 403 — {dica}", elapsed)
    if status == 429:
        return CheckResult("llm", False, "HTTP 429 — cota esgotada ou rate limit no modelo", elapsed)
    if status == 0:
        return CheckResult("llm", False, f"erro de conexão: {corpo[:160]}", elapsed)
    return CheckResult("llm", False, f"HTTP {status}: {corpo[:160]}", elapsed)


def test_webhook_url(canal: str, webhook_url: str, *, timeout: float = 10.0) -> CheckResult:
    """Envia mensagem curta de validação para o webhook configurado."""
    payloads: dict[str, dict[str, Any]] = {
        "google-chat": {"text": "[incident-pipeline-cli] Teste de conectividade do webhook OK."},
        "slack": {"text": "[incident-pipeline-cli] Teste de conectividade do webhook OK."},
        "teams": {"text": "[incident-pipeline-cli] Teste de conectividade do webhook OK."},
    }
    status, corpo, elapsed = _http_request(
        webhook_url,
        method="POST",
        json_body=payloads[canal],
        timeout=timeout,
    )
    if 200 <= status < 300:
        return CheckResult(f"webhook:{canal}", True, f"HTTP {status} (mensagem de teste entregue)", elapsed)
    if status == 0:
        return CheckResult(f"webhook:{canal}", False, f"erro de conexão: {corpo[:160]}", elapsed)
    return CheckResult(f"webhook:{canal}", False, f"HTTP {status}: {corpo[:160]}", elapsed)


def check_source(name: str, url: str, path: str, *, timeout: float = 5.0) -> CheckResult:
    """Valida disponibilidade HTTP de uma fonte (Alertmanager, Loki, Ingest)."""
    alvo = url.rstrip("/") + path
    status, corpo, elapsed = _http_request(alvo, method="GET", timeout=timeout)
    if 200 <= status < 300:
        return CheckResult(name, True, f"HTTP {status} ({alvo})", elapsed)
    if status == 0:
        return CheckResult(name, False, f"sem resposta em {alvo}: {corpo[:140]}", elapsed)
    return CheckResult(name, False, f"HTTP {status} em {alvo}: {corpo[:140]}", elapsed)


def _kubectl_cmd(kubectl_bin: str, args: list[str]) -> list[str]:
    return [*shlex.split(kubectl_bin), *args]


def _run_kubectl(kubectl_bin: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = _kubectl_cmd(kubectl_bin, args)
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def patch_secret_key(
    kubectl_bin: str,
    namespace: str,
    secret_name: str,
    key: str,
    value: str,
    *,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Atualiza uma chave específica no Secret (base64) sem exibir o valor."""
    if dry_run:
        return True, f"[dry-run] patch secret/{secret_name} -n {namespace} key={key} ({len(value)} bytes)"
    b64 = base64.b64encode(value.encode("utf-8")).decode("ascii")
    patch = json.dumps({"data": {key: b64}})
    proc = _run_kubectl(
        kubectl_bin,
        ["-n", namespace, "patch", "secret", secret_name, "-p", patch],
    )
    if proc.returncode != 0:
        return False, proc.stderr.strip() or proc.stdout.strip()
    return True, f"secret/{secret_name} atualizado (key={key}, {len(value)} bytes)"


def restart_deployment(
    kubectl_bin: str,
    namespace: str,
    deployment: str,
    *,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Reinicia deployment e aguarda rollout."""
    if dry_run:
        return True, f"[dry-run] rollout restart deploy/{deployment} -n {namespace}"
    proc = _run_kubectl(kubectl_bin, ["-n", namespace, "rollout", "restart", f"deploy/{deployment}"])
    if proc.returncode != 0:
        return False, proc.stderr.strip() or proc.stdout.strip()
    status = _run_kubectl(
        kubectl_bin,
        ["-n", namespace, "rollout", "status", f"deploy/{deployment}", "--timeout=120s"],
    )
    if status.returncode != 0:
        return False, status.stderr.strip() or status.stdout.strip()
    return True, f"deploy/{deployment} reiniciado com sucesso"


def _print_result(res: CheckResult) -> None:
    tag = "OK  " if res.ok else "FAIL"
    lat = f" [{res.elapsed_ms}ms]" if res.elapsed_ms else ""
    print(f"[{tag}] {res.name:<18} {res.detail}{lat}")


def _cmd_set_llm(args: argparse.Namespace) -> int:
    api_key = os.getenv("LLM_API_KEY") or getpass.getpass("Cole a API key do LLM (oculta): ").strip()
    if not api_key:
        print("[FAIL] Chave vazia — abortado.", file=sys.stderr)
        return 1

    if not args.skip_test:
        res = test_llm_endpoint(args.base_url, api_key, args.model, timeout=args.timeout)
        _print_result(res)
        if not res.ok:
            print("Secret NÃO foi alterado porque o teste falhou (use --skip-test para forçar).", file=sys.stderr)
            return 1

    ok, msg = patch_secret_key(
        args.kubectl, args.namespace, args.secret, args.key_name, api_key, dry_run=args.dry_run
    )
    print(f"[{'OK  ' if ok else 'FAIL'}] {msg}")
    if not ok:
        return 1

    if args.restart:
        ok_r, msg_r = restart_deployment(
            args.kubectl, args.namespace, "agent-especialista", dry_run=args.dry_run
        )
        print(f"[{'OK  ' if ok_r else 'FAIL'}] {msg_r}")
        if not ok_r:
            return 1
    return 0


def _cmd_set_webhook(args: argparse.Namespace) -> int:
    webhook_url = os.getenv("WEBHOOK_URL") or getpass.getpass(
        f"Cole a URL do webhook ({args.canal}, oculta): "
    ).strip()
    parsed = urllib.parse.urlparse(webhook_url)
    allowed_schemes = ("https", "http") if args.allow_http else ("https",)
    if parsed.scheme not in allowed_schemes or not parsed.netloc:
        print(f"[FAIL] URL inválida (esquemas aceitos: {', '.join(allowed_schemes)}).", file=sys.stderr)
        return 1

    if args.send_test:
        res = test_webhook_url(args.canal, webhook_url, timeout=args.timeout)
        _print_result(res)
        if not res.ok:
            print("Secret NÃO foi alterado porque o teste de webhook falhou.", file=sys.stderr)
            return 1

    secret_key = WEBHOOK_SECRET_KEYS[args.canal]
    ok, msg = patch_secret_key(
        args.kubectl, args.namespace, args.secret, secret_key, webhook_url, dry_run=args.dry_run
    )
    print(f"[{'OK  ' if ok else 'FAIL'}] {msg}")
    if not ok:
        return 1

    if args.restart:
        ok_r, msg_r = restart_deployment(
            args.kubectl, args.namespace, "agent-handoff", dry_run=args.dry_run
        )
        print(f"[{'OK  ' if ok_r else 'FAIL'}] {msg_r}")
        if not ok_r:
            return 1
    return 0


def _cmd_check_sources(args: argparse.Namespace) -> int:
    checks: list[CheckResult] = []
    if args.alertmanager_url:
        checks.append(check_source("alertmanager", args.alertmanager_url, "/api/v2/status", timeout=args.timeout))
    if args.loki_url:
        checks.append(check_source("loki", args.loki_url, "/ready", timeout=args.timeout))
    if args.ingest_url:
        checks.append(check_source("ingest", args.ingest_url, "/health", timeout=args.timeout))

    if not checks:
        print("Nenhuma fonte informada. Passe --alertmanager-url, --loki-url e/ou --ingest-url.", file=sys.stderr)
        return 2

    for res in checks:
        _print_result(res)
    return 0 if all(c.ok for c in checks) else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    falhas = 0

    # 1. Pods do namespace
    proc_pods = _run_kubectl(args.kubectl, ["-n", args.namespace, "get", "pods", "-o", "json"])
    if proc_pods.returncode != 0:
        _print_result(CheckResult("k8s:pods", False, proc_pods.stderr.strip() or "erro ao listar pods"))
        falhas += 1
    else:
        pods = json.loads(proc_pods.stdout).get("items", [])
        if not pods:
            _print_result(CheckResult("k8s:pods", False, f"nenhum pod no namespace {args.namespace}"))
            falhas += 1
        else:
            nao_prontos = []
            for pod in pods:
                nome = pod["metadata"]["name"]
                fase = pod.get("status", {}).get("phase", "Unknown")
                statuses = pod.get("status", {}).get("containerStatuses", [])
                pronto = bool(statuses) and all(c.get("ready") for c in statuses)
                if fase != "Running" or not pronto:
                    nao_prontos.append(f"{nome}({fase})")
            if nao_prontos:
                _print_result(CheckResult("k8s:pods", False, f"não prontos: {', '.join(nao_prontos)}"))
                falhas += 1
            else:
                _print_result(CheckResult("k8s:pods", True, f"{len(pods)}/{len(pods)} pods Running/Ready"))

    # 2. Chaves no Secret (apenas presença e tamanho, nunca o valor)
    proc_sec = _run_kubectl(args.kubectl, ["-n", args.namespace, "get", "secret", args.secret, "-o", "json"])
    secret_data: dict[str, str] = {}
    if proc_sec.returncode != 0:
        _print_result(CheckResult("k8s:secret", False, proc_sec.stderr.strip() or f"secret {args.secret} ausente"))
        falhas += 1
    else:
        secret_data = json.loads(proc_sec.stdout).get("data") or {}
        presentes = []
        for k in KNOWN_SECRET_KEYS:
            if secret_data.get(k):
                nbytes = len(base64.b64decode(secret_data[k]))
                presentes.append(f"{k}({nbytes}B)")
        resumo = ", ".join(presentes) if presentes else "nenhuma chave conhecida preenchida"
        _print_result(CheckResult("k8s:secret", bool(presentes), resumo))
        if not presentes:
            falhas += 1

    # 3. Teste opcional de LLM usando a chave já gravada no Secret
    if args.test_llm:
        raw_b64 = secret_data.get("openai-api-key", "")
        if not raw_b64:
            _print_result(CheckResult("llm", False, "openai-api-key ausente no Secret"))
            falhas += 1
        else:
            api_key = base64.b64decode(raw_b64).decode("utf-8", errors="replace").strip()
            res_llm = test_llm_endpoint(args.base_url, api_key, args.model, timeout=args.timeout)
            _print_result(res_llm)
            if not res_llm.ok:
                falhas += 1

    # 4. Fontes opcionais
    for name, url, path in (
        ("alertmanager", args.alertmanager_url, "/api/v2/status"),
        ("loki", args.loki_url, "/ready"),
        ("ingest", args.ingest_url, "/health"),
    ):
        if url:
            res = check_source(name, url, path, timeout=args.timeout)
            _print_result(res)
            if not res.ok:
                falhas += 1

    return 0 if falhas == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="incident-pipeline-cli",
        description="Configuração e preflight do incident-pipeline (Secret, LLM, webhooks e fontes).",
    )
    parser.add_argument(
        "--kubectl",
        default=os.getenv("IP_KUBECTL", "kubectl"),
        help='Comando kubectl (ex.: "microk8s kubectl"). Env: IP_KUBECTL.',
    )
    parser.add_argument(
        "--namespace",
        default=os.getenv("IP_NAMESPACE", "incident-pipeline"),
        help="Namespace do pipeline (default: incident-pipeline).",
    )
    parser.add_argument(
        "--secret",
        default=os.getenv("IP_SECRET", "agent-secrets"),
        help="Nome do Secret (default: agent-secrets).",
    )
    parser.add_argument("--timeout", type=float, default=15.0, help="Timeout HTTP em segundos.")

    sub = parser.add_subparsers(dest="command", required=True)

    p_llm = sub.add_parser("set-llm", help="Valida e grava chave de LLM no Secret.")
    p_llm.add_argument("--base-url", default="https://openrouter.ai/api/v1")
    p_llm.add_argument("--model", required=True, help="Modelo a testar (ex.: nvidia/nemotron-3-ultra-550b-a55b:free).")
    p_llm.add_argument(
        "--key-name",
        default="openai-api-key",
        choices=("openai-api-key", "anthropic-api-key"),
    )
    p_llm.add_argument("--skip-test", action="store_true", help="Grava sem testar o endpoint antes.")
    p_llm.add_argument("--restart", action="store_true", help="Reinicia deploy/agent-especialista após gravar.")
    p_llm.add_argument("--dry-run", action="store_true", help="Não altera o cluster.")
    p_llm.set_defaults(func=_cmd_set_llm)

    p_wh = sub.add_parser("set-webhook", help="Valida e grava webhook de notificação no Secret.")
    p_wh.add_argument("--canal", required=True, choices=tuple(WEBHOOK_SECRET_KEYS.keys()))
    p_wh.add_argument("--send-test", action="store_true", help="Envia mensagem de teste antes de gravar.")
    p_wh.add_argument("--allow-http", action="store_true", help="Permite URL http:// (apenas dev/local).")
    p_wh.add_argument("--restart", action="store_true", help="Reinicia deploy/agent-handoff após gravar.")
    p_wh.add_argument("--dry-run", action="store_true", help="Não altera o cluster.")
    p_wh.set_defaults(func=_cmd_set_webhook)

    p_src = sub.add_parser("check-sources", help="Valida conectividade com Alertmanager, Loki e Ingest.")
    p_src.add_argument("--alertmanager-url", default="")
    p_src.add_argument("--loki-url", default="")
    p_src.add_argument("--ingest-url", default="")
    p_src.set_defaults(func=_cmd_check_sources)

    p_doc = sub.add_parser("doctor", help="Preflight completo: pods, Secret, LLM (opcional) e fontes.")
    p_doc.add_argument("--test-llm", action="store_true", help="Testa a openai-api-key já gravada no Secret.")
    p_doc.add_argument("--base-url", default="https://openrouter.ai/api/v1")
    p_doc.add_argument("--model", default="nvidia/nemotron-3-ultra-550b-a55b:free")
    p_doc.add_argument("--alertmanager-url", default="")
    p_doc.add_argument("--loki-url", default="")
    p_doc.add_argument("--ingest-url", default="")
    p_doc.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
