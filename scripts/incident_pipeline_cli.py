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

# ConfigMap de configuração de runtime, de NOME FIXO e fora do kustomize.
# Separado do `agent-config` (que tem hash) de propósito: ver patch_configmap_key.
SETTINGS_CONFIGMAP = "pipeline-settings"

WEBHOOK_SECRET_KEYS: dict[str, str] = {
    "google-chat": "google-chat-webhook-url",
    "slack": "slack-webhook-url",
    "teams": "teams-webhook-url",
    # O handoff já enviava para Discord (`_enviar_discord`) e o Secret já tinha a
    # chave, mas o CLI não a expunha: não havia caminho suportado para configurar
    # o canal. Descoberto ao usar um webhook real de Discord.
    "discord": "discord-webhook-url",
}

KNOWN_SECRET_KEYS: tuple[str, ...] = (
    "openai-api-key",
    "anthropic-api-key",
    "google-chat-webhook-url",
    "slack-webhook-url",
    "teams-webhook-url",
    "discord-webhook-url",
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
    # User-Agent explícito. O default do urllib (`Python-urllib/3.x`) é bloqueado
    # pela Cloudflare que protege o discord.com com `error code: 1010` (403).
    # Isso não é hipótese: medido contra o webhook real, e o teste de webhook
    # corretamente se recusou a gravar o Secret por causa disso.
    req_headers.setdefault("User-Agent", "incident-pipeline-cli/1.0")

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
        # Discord usa o formato de webhook do Discord (campo `content`), não `text`.
        # Com `text` a API responde 400 e o teste daria falso negativo.
        "discord": {"content": "[incident-pipeline-cli] Teste de conectividade do webhook OK."},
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


def patch_configmap_key(
    kubectl_bin: str,
    namespace: str,
    configmap_name: str,
    pares: dict[str, str],
    *,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Cria/atualiza chaves num ConfigMap de nome FIXO.

    POR QUE NOME FIXO (e não o ConfigMap com hash do kustomize):
        O `configMapGenerator` do kustomize põe um hash no nome a cada mudança
        de conteúdo. Gravar no ConfigMap com hash hoje significa que o próximo
        `apply -k` cria OUTRO nome e o Deployment passa a apontar para o novo,
        vazio das nossas alterações — a configuração some. Medido: havia dois
        `agent-config-*` no namespace. Por isso a configuração de runtime vive
        em `pipeline-settings`, de nome estável, fora do kustomize.
    """
    if dry_run:
        return True, f"[dry-run] configmap/{configmap_name} <- {sorted(pares)}"
    proc_get = _run_kubectl(kubectl_bin, ["-n", namespace, "get", "configmap", configmap_name])
    if proc_get.returncode != 0:
        # `create configmap` exige UMA flag `--from-literal` POR valor; passar
        # `--from-literal k=v1 v2` falha com "exactly one NAME is required".
        args = ["-n", namespace, "create", "configmap", configmap_name]
        for chave, valor in pares.items():
            args.extend(["--from-literal", f"{chave}={valor}"])
        proc = _run_kubectl(kubectl_bin, args)
        if proc.returncode != 0:
            return False, proc.stderr.strip() or proc.stdout.strip()
        return True, f"configmap/{configmap_name} criado ({len(pares)} chaves)"

    patch = json.dumps({"data": pares})
    proc = _run_kubectl(kubectl_bin, ["-n", namespace, "patch", "configmap", configmap_name, "-p", patch])
    if proc.returncode != 0:
        return False, proc.stderr.strip() or proc.stdout.strip()
    return True, f"configmap/{configmap_name} atualizado ({sorted(pares)})"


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
    """Grava a chave no Secret E o modelo/base-url no ConfigMap — os três juntos.

    ANTES: o `--model` era usado só para o teste e descartado; o agente
    continuava com o modelo do manifest. O CLI respondia `[OK]` e o operador
    acreditava que a troca tinha valido. Medido nesta base: `set-llm --model
    openai/gpt-4o-mini` passou, e o especialista seguiu em outro modelo.
    """
    api_key = os.getenv("LLM_API_KEY") or getpass.getpass("Cole a API key do LLM (oculta): ").strip()
    if not api_key:
        print("[FAIL] Chave vazia — abortado.", file=sys.stderr)
        return 1

    if not args.skip_test:
        res = test_llm_endpoint(args.base_url, api_key, args.model, timeout=args.timeout)
        _print_result(res)
        if not res.ok:
            print("Nada foi alterado porque o teste falhou (use --skip-test para forçar).", file=sys.stderr)
            return 1

    ok, msg = patch_secret_key(
        args.kubectl, args.namespace, args.secret, args.key_name, api_key, dry_run=args.dry_run
    )
    print(f"[{'OK  ' if ok else 'FAIL'}] {msg}")
    if not ok:
        return 1

    # Sem estes dois, a chave sozinha não muda nada no agente.
    ok_c, msg_c = patch_configmap_key(
        args.kubectl,
        args.namespace,
        SETTINGS_CONFIGMAP,
        {"modelo-llm": args.model, "llm-base-url": args.base_url},
        dry_run=args.dry_run,
    )
    print(f"[{'OK  ' if ok_c else 'FAIL'}] {msg_c}")
    if not ok_c:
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


def resolver_secret(kubectl_bin: str, namespace: str, secret: str) -> tuple[str, str | None]:
    """Resolve o nome real do Secret quando `secret == "auto"`.

    O secretGenerator do kustomize adiciona um sufixo de hash ao nome
    (`agent-secrets` -> `agent-secrets-ck8hc7hm5c`). Usar o nome literal em
    deploy kustomize falha com NotFound, então o CLI descobre o nome no cluster.

    Devolve (nome_resolvido, erro). Em caso de falha, mantém o literal
    `agent-secrets` e devolve a mensagem para o chamador reportar.
    """
    if secret and secret != "auto":
        return secret, None

    proc = _run_kubectl(
        kubectl_bin,
        ["-n", namespace, "get", "secrets", "-o", "jsonpath={.items[*].metadata.name}"],
    )
    if proc.returncode != 0:
        return "agent-secrets", proc.stderr.strip() or "não foi possível listar secrets"

    todos = proc.stdout.split()
    candidatos = [n for n in todos if n == "agent-secrets" or n.startswith("agent-secrets-")]
    if not candidatos:
        return "agent-secrets", f"nenhum secret 'agent-secrets*' no namespace {namespace}"
    # Preferência: o nome exato.
    exato = [n for n in candidatos if n == "agent-secrets"]
    if exato:
        return exato[0], None

    # Com vários secrets com sufixo de hash (acontece quando o kustomize muda o
    # conteúdo: sobra o antigo, órfão), NÃO escolher o primeiro em ordem
    # alfabética — ele pode ser justamente o órfão. Este bug foi medido: o CLI
    # gravou o webhook em `agent-secrets-ck8hc7hm5c` enquanto os 5 Deployments
    # referenciavam `agent-secrets-dt58hgb65t`, e a entrega continuou falhando
    # sem nenhuma mensagem de erro apontando para essa divergência.
    #
    # Fonte da verdade: o que os Deployments do namespace montam como env.
    proc_dep = _run_kubectl(
        kubectl_bin, ["-n", namespace, "get", "deploy", "-o", "json"]
    )
    if proc_dep.returncode == 0:
        try:
            usados: list[str] = []
            for dep in json.loads(proc_dep.stdout).get("items", []):
                containers = dep.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
                for c in containers:
                    for env in c.get("env", []) or []:
                        ref = (env.get("valueFrom") or {}).get("secretKeyRef") or {}
                        nome = ref.get("name")
                        if nome in candidatos and nome not in usados:
                            usados.append(nome)
            if len(usados) == 1:
                return usados[0], None
            if len(usados) > 1:
                aviso = (
                    f"atenção: Deployments referenciam {len(usados)} secrets distintos "
                    f"({', '.join(usados)}); usei o primeiro — passe --secret para escolher"
                )
                return usados[0], aviso
        except (ValueError, KeyError, TypeError):
            pass

    return candidatos[0], (
        f"não foi possível determinar qual secret os Deployments usam; "
        f"usei '{candidatos[0]}' (candidatos: {', '.join(candidatos)})"
    )


def _ler_settings_llm(kubectl_bin: str, namespace: str) -> tuple[str, str, str]:
    """Lê modelo e base URL de onde o agente realmente lê.

    Ordem: ConfigMap `pipeline-settings` (fonte de runtime, escrita por
    set-llm) e, se ausente, o env do Deployment — que pode vir de um
    ConfigMap com hash do kustomize ou do Helm.
    """
    modelo = base_url = ""
    proc = _run_kubectl(kubectl_bin, ["-n", namespace, "get", "configmap", SETTINGS_CONFIGMAP, "-o", "json"])
    fonte = SETTINGS_CONFIGMAP
    if proc.returncode == 0:
        try:
            dados = json.loads(proc.stdout).get("data") or {}
            modelo = (dados.get("modelo-llm") or "").strip()
            base_url = (dados.get("llm-base-url") or "").strip()
        except ValueError:
            pass
    if not (modelo and base_url):
        # Fallback: o que o Deployment recebe, resolvendo refs de ConfigMap.
        proc_d = _run_kubectl(kubectl_bin, ["-n", namespace, "get", "deploy", "agent-especialista", "-o", "json"])
        if proc_d.returncode == 0:
            try:
                dep = json.loads(proc_d.stdout)
                c = dep["spec"]["template"]["spec"]["containers"][0]
                valores: dict[str, str] = {}
                for chave in ("MODELO_LLM", "LLM_BASE_URL"):
                    for env in c.get("env") or []:
                        if env.get("name") != chave:
                            continue
                        if env.get("value") is not None:
                            valores[chave] = str(env["value"])
                        else:
                            ref = (env.get("valueFrom") or {}).get("configMapKeyRef") or {}
                            if ref.get("name") and ref.get("key"):
                                p2 = _run_kubectl(
                                    kubectl_bin,
                                    ["-n", namespace, "get", "configmap", ref["name"], "-o", "json"],
                                )
                                if p2.returncode == 0:
                                    valores[chave] = (
                                        json.loads(p2.stdout).get("data", {}).get(ref["key"], "")
                                    )
                modelo = modelo or valores.get("MODELO_LLM", "")
                base_url = base_url or valores.get("LLM_BASE_URL", "")
                if valores:
                    fonte = f"{SETTINGS_CONFIGMAP} + deploy/agent-especialista"
            except (ValueError, KeyError, IndexError, TypeError):
                pass
    return modelo, base_url, fonte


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

    # 3. LLM: confere o que ESTÁ CONFIGURADO (modelo e url vêm do cluster, não
    #    de default do CLI). Um default aqui mentiria: o CLI testaria um modelo
    #    que o agente não usa.
    if args.test_llm:
        modelo, base_url, fonte = _ler_settings_llm(args.kubectl, args.namespace)
        _print_result(
            CheckResult("llm:config", bool(modelo and base_url), f"modelo={modelo or 'AUSENTE'} url={base_url or 'AUSENTE'} ({fonte})")
        )
        if not (modelo and base_url):
            falhas += 1
        else:
            raw_b64 = secret_data.get("openai-api-key", "")
            if not raw_b64:
                _print_result(CheckResult("llm", False, "openai-api-key ausente no Secret"))
                falhas += 1
            else:
                api_key = base64.b64decode(raw_b64).decode("utf-8", errors="replace").strip()
                res_llm = test_llm_endpoint(base_url, api_key, modelo, timeout=args.timeout)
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
        default=os.getenv("IP_NAMESPACE", "agent-system"),
        help=(
            "Namespace do pipeline (default: agent-system). Env: IP_NAMESPACE. "
            "O default acompanha charts/incident-pipeline/; use --namespace para "
            "outro ambiente."
        ),
    )
    parser.add_argument(
        "--secret",
        default=os.getenv("IP_SECRET", "auto"),
        help=(
            "Nome do Secret (default: auto). Com 'auto' o nome real é descoberto "
            "no cluster, porque o kustomize gera sufixo (ex.: "
            "agent-secrets-ck8hc7hm5c) — usar o nome literal 'agent-secrets' "
            "falhava com NotFound em deploy kustomize."
        ),
    )
    parser.add_argument("--timeout", type=float, default=15.0, help="Timeout HTTP em segundos.")

    sub = parser.add_subparsers(dest="command", required=True)

    p_llm = sub.add_parser(
        "set-llm",
        help="Valida e grava chave (Secret) + modelo e base URL (ConfigMap).",
    )
    # Sem default: exigir explícito evita gravar um provedor diferente do que o
    # operador pediu na chave. Era `https://openrouter.ai/api/v1` fixo aqui,
    # enquanto o manifest podia apontar para outro lugar — divergência silenciosa.
    p_llm.add_argument("--base-url", required=True, help="Endpoint OpenAI-compatible (ex.: https://openrouter.ai/api/v1).")
    p_llm.add_argument("--model", required=True, help="Modelo (ex.: nvidia/nemotron-3-ultra-550b-a55b:free).")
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
    # Sem defaults: doctor LÊ a configuração do cluster. Um default aqui
    # testaria um modelo que o agente não usa e daria "OK" falso.
    p_doc.add_argument("--alertmanager-url", default="")
    p_doc.add_argument("--loki-url", default="")
    p_doc.add_argument("--ingest-url", default="")
    p_doc.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Todo subcomando toca o Secret pelo nome. Resolver "auto" aqui, num único
    # ponto, evita que cada comando repita a descoberta (e evita regressão de
    # um deles voltar a usar o nome literal).
    #
    # `--dry-run` promete não tocar o cluster: nesse caso a descoberta é
    # pulada e o nome literal aparece só na mensagem do que seria feito.
    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        args.secret = args.secret if args.secret != "auto" else "agent-secrets"
    else:
        args.secret, erro_secret = resolver_secret(args.kubectl, args.namespace, args.secret)
        if erro_secret:
            # Não aborta: o `doctor` reporta o problema como check, e os
            # comandos de escrita falham no patch com a mensagem real.
            print(f"[aviso] secret não resolvido: {erro_secret}", file=sys.stderr)

    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
