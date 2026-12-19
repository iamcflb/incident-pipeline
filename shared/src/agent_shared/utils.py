"""
Shared utilities for all agents.
"""
import hashlib
import json
import logging
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .schemas import PipelineRecord, StatusProcessamento

# Counter para garantir IDs únicos em testes rápidos
_pipeline_id_counter = 0


class _JsonLogFormatter(logging.Formatter):
    """Serializa registros de log como JSON válido (uma linha por evento).

    Usar `json.dumps` evita JSON malformado e log injection quando a mensagem
    contém aspas ou quebras de linha.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "agent": record.name,
            "message": record.getMessage(),
        }
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(level: str = "INFO", agent_name: str = "agent") -> logging.Logger:
    """Configura logging estruturado JSON para Loki."""
    logger = logging.getLogger(agent_name)
    logger.setLevel(getattr(logging, level.upper()))

    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(_JsonLogFormatter())
        logger.addHandler(handler)

    return logger


def gerar_pipeline_id(conteudo: str) -> str:
    """Gera ID único para o pipeline baseado no hash do conteúdo + timestamp + counter."""
    global _pipeline_id_counter
    _pipeline_id_counter += 1
    hash_curto = hashlib.sha256(conteudo.encode()).hexdigest()[:12]
    timestamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")[:-3]  # milissegundos
    return f"pipe-{timestamp}-{hash_curto}-{_pipeline_id_counter:04d}"


def caminho_record(artefato: str | Path) -> Path:
    """
    Record sidecar de um artefato (B-03).

    A cadeia, para bruto_001.txt:
        bruto_001_limpo.txt                    <- consumido pelo triador
        bruto_001_limpo.record.json            <- sidecar com o pipeline_id
        bruto_001_limpo.classificacao.json
        bruto_001_limpo.classificacao.analise.json
        bruto_001_limpo.classificacao.handoff.json

    Qualquer sufixo derivado do MESMO stem aponta para o mesmo record, então
    nenhuma etapa precisa receber o caminho do record explicitamente.
    """
    artefato = Path(artefato)
    nome = artefato.name
    # Ordem importa: o mais específico primeiro.
    for sufixo in (
        ".classificacao.analise.json",
        ".classificacao.handoff.json",
        ".classificacao.json",
        ".analise.json",
    ):
        if nome.endswith(sufixo):
            base = nome[: -len(sufixo)]
            return artefato.with_name(f"{base}.record.json")

    if nome.endswith(".record.json"):
        return artefato

    if nome.endswith("_limpo.txt"):
        return artefato.with_name(f"{nome[: -len('.txt')]}.record.json")

    if nome.endswith(".txt"):
        return artefato.with_name(f"{nome[: -len('.txt')]}_limpo.record.json")

    return artefato.with_name(f"{artefato.stem}.record.json")


def ler_pipeline_id(artefato: str | Path) -> str | None:
    """
    pipeline_id do record sidecar, se existir. None quando não há record.

    Usado para CORRELACIONAR as etapas; a ausência não é erro (o artefato pode
    ter vindo de fora do pipeline), então quem chama deve gerar um id novo.
    """
    caminho = caminho_record(artefato)
    if not caminho.exists():
        return None
    try:
        dados = json.loads(caminho.read_text(encoding="utf-8"))
        valor = dados.get("pipeline_id")
        return str(valor) if valor else None
    except (json.JSONDecodeError, OSError):
        return None


def atualizar_record_sidecar(artefato: str | Path, **campos: Any) -> bool:
    """
    Atualiza o record sidecar do artefato com status e campos de etapa.

    Devolve False quando não existe record (nada a fazer). Best-effort: uma
    falha aqui não pode derrubar o processamento do incidente, porque o
    artefato principal já foi gravado.
    """
    caminho = caminho_record(artefato)
    if not caminho.exists():
        return False
    try:
        record = carregar_json(caminho, PipelineRecord)
        record = atualizar_pipeline_record(record, **campos)
        salvar_json(caminho, record)
        return True
    except Exception:  # noqa: BLE001 - sidecar é auditoria, não caminho crítico
        return False


def salvar_json(caminho: str | Path, dados: dict | BaseModel) -> None:
    """
    Salva dados como JSON formatado, de forma ATÔMICA.

    O JSON é o canal entre agentes: o próximo watcher pode abrir o arquivo a
    qualquer instante. Escrever direto no destino expõe um arquivo pela metade
    (JSONDecodeError no consumidor, que então pula o incidente). Aqui a escrita
    vai para um temporário no mesmo diretório e é publicada com os.replace,
    que é atômico dentro do mesmo filesystem.
    """
    caminho = Path(caminho)
    caminho.parent.mkdir(parents=True, exist_ok=True)

    if hasattr(dados, "model_dump"):
        dados = dados.model_dump(mode="json")

    fd, tmp = tempfile.mkstemp(dir=str(caminho.parent), prefix=f".{caminho.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dados, f, ensure_ascii=False, indent=2, default=str)
        os.replace(tmp, caminho)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def carregar_json(caminho: str | Path, modelo: type | None = None) -> Any:
    """Carrega JSON e opcionalmente valida com Pydantic."""
    with open(caminho, "r", encoding="utf-8") as f:
        dados = json.load(f)

    if modelo and hasattr(modelo, "model_validate"):
        return modelo.model_validate(dados)
    return dados


def atualizar_pipeline_record(
    record: PipelineRecord,
    status: StatusProcessamento,
    **campos: Any
) -> PipelineRecord:
    """Atualiza um PipelineRecord com novo status e campos."""
    record.status = status
    record.atualizado_em = datetime.now(UTC)
    for k, v in campos.items():
        if hasattr(record, k):
            setattr(record, k, v)
    return record


# ===================== Redaction Patterns =====================

# Ordem importa: patterns mais específicos primeiro
PADROES_SENSIVEIS_DEFAULT = [
    # Chaves privadas PEM multi-linha (antes de padrões por linha)
    (
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        "private_key",
    ),
    # JWT (deve vir antes de token genérico) - matcha JWT puro ou prefixado
    (r"(?i)(?:token\s*[:=]\s*)?(eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)", "jwt"),
    # Webhooks com segredo na URL (Slack, Google Chat)
    (r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+", "webhook"),
    (r"(?i)https://chat\.googleapis\.com/v1/spaces/[^\s\"'<>]+", "webhook"),
    # Tokens de plataformas conhecidas sem prefixo key=value
    (r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b", "token"),
    (r"\bglpat-[A-Za-z0-9_-]{20,}\b", "token"),
    (r"\b(?:sk-ant-[A-Za-z0-9_-]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{20,})\b", "token"),
    # Headers Authorization: Bearer <opaco> / Basic <base64>
    (r"(?i)Authorization\s*:\s*Bearer\s+(?!token\s*[:=]|\[REDACTED:)[^\s\"']+", "token"),
    (r"(?i)Authorization\s*:\s*Basic\s+[A-Za-z0-9+/=]{6,}", "token"),
    # XML configs (Hadoop/Hive/Spring): <name>...Password</name><value>...</value> e tags diretas
    (
        r"(?i)<name>[^<]*(?:password|secret|token|keytab)[^<]*</name>\s*<value>[^<]+</value>",
        "senha",
    ),
    (r"(?i)<(?:password|secret|token|apikey|api_key)>[^<]+</(?:password|secret|token|apikey|api_key)>", "senha"),
    # Database / JDBC URLs com credencial embutida
    (
        r"(?i)(?:jdbc:)?(?:postgresql|postgres|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|hive2|trino|oracle:thin)://[^:\s/@]+:[^@\s]+@",
        "db_url",
    ),
    # Senhas (com ou sem aspas, inclusive JSON/YAML)
    (
        r'(?i)(?:"?\b(?:senha|password|pwd|pass)\b"?)\s*[:=]\s*(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;]+)',
        "senha",
    ),
    # Tokens específicos (access_token, refresh_token, api_key, apikey)
    (
        r'(?i)(?:"?\b(?:access_token|refresh_token|api_key|apikey)\b"?)\s*[:=]\s*(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;]+)',
        "token",
    ),
    # Token genérico (não JWT)
    (
        r'(?i)(?:"?\btoken\b"?)\s*[:=]\s*(?![A-Za-z0-9_-]*\.[A-Za-z0-9_-]*\.)(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;]+)',
        "token",
    ),
    # Secrets
    (
        r'(?i)(?:"?\b(?:secret|client_secret)\b"?)\s*[:=]\s*(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;]+)',
        "secret",
    ),
    # Keytab / Kerberos
    (r'(?i)(?:"?\bkeytab\b"?)\s*[:=]\s*(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;]+)', "keytab"),
    # AWS
    (r"AKIA[0-9A-Z]{16}", "aws_access_key"),
    (
        r'(?i)(?:"?\baws_secret_access_key\b"?)\s*[:=]\s*(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;]+)',
        "aws_secret",
    ),
    # Generic key=value patterns
    (
        r'(?i)(?:"?\b(?:private_key|ssh_key|cert)\b"?)\s*[:=]\s*(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;]+)',
        "private_key",
    ),
    # ===== S-01 (plano de segurança, fase 1.1): chaves COMPOSTAS =====
    # O padrão `senha=...` acima exige que a CHAVE seja exatamente a palavra.
    # Em identificadores compostos o sufixo quebra o match:
    #   DB_PASSWORD=, APP_SECRET_KEY=, fs.s3a.secret.key=, keyStorePassword=
    # Aqui a chave pode ser qualquer identificador que CONTENHA password/secret/
    # token/credential (senioridade do sufixo manda), em k=v com separador
    # EXPLÍCITO (`=` ou `:`). A forma com espaço fica nas flags de CLI abaixo —
    # um espaço genérico ("password policy", "senha incorreta") não é segredo,
    # e redigi-lo destruiria o diagnóstico (falso positivo medido no 1.1.4).
    (
        r'(?i)\b[A-Za-z0-9_.-]*(?:password|senha|secret|token|credential|keytab)[A-Za-z0-9_.-]*'
        r'\s*[:=]\s*(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;&]+)',
        "senha",
    ),
    # ===== S-01: flags de CLI com espaço (--password X, -p X) =====
    (
        r'(?i)(?<![\w-])(?:--?)(?:password|senha|secret|token|api-key|apikey)\s+(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;&]+)',
        "senha",
    ),
    # ===== S-01: property Spark/Hadoop com espaço (executorEnv, sparkconf) =====
    # `spark.executorEnv.PASSWORD valor` — a palavra sensível encerra o nome da
    # property e o valor é o token seguinte.
    (
        r'(?i)\b[A-Za-z0-9_.-]*(?:executorEnv|SparkConf|hadoop_security)[A-Za-z0-9_.-]*'
        r'(?:password|senha|secret|token)[A-Za-z0-9_.-]*\s+'
        r'(?:"[^"\r\n]+"|\'[^\'\r\n]+\'|[^\s,;&]+)',
        "senha",
    ),
    # ===== S-01: webhooks cuja URL INTEIRA é o segredo =====
    # Discord, Teams/Office, Slack (já coberto acima, reforçado aqui para
    # formas novas), Google Chat (idem) e qualquer path com token opaco.
    (r"https://(?:canary\.)?discord(?:app)?\.com/api/webhooks/[^\s\"'<>]+", "webhook"),
    (
        r"https://(?:outlook\.office|webhook\.office)\.com/webhook[a-z0-9/-]*[^\s\"'<>]*",
        "webhook",
    ),
    (r"https://hooks\.slack\.com/services/[^\s\"'<>]+", "webhook"),
    (r"https://chat\.googleapis\.com/v1/spaces/[^\s\"'<>]+", "webhook"),
]


def carregar_padroes_customizados(
    caminho: str | Path | None = None,
    inline: str | None = None,
) -> list[str]:
    """Carrega padrões regex extras de arquivo (um por linha) e/ou string inline.

    Permite que cada ambiente adicione regras próprias (ex.: padrões de host,
    domínio interno ou formatos corporativos) via ConfigMap/env sem alterar o
    código do projeto. Linhas vazias e comentários iniciados por '#' são ignorados.
    """
    padroes: list[str] = []

    if caminho:
        path = Path(caminho)
        if path.is_file():
            for linha in path.read_text(encoding="utf-8").splitlines():
                limpa = linha.strip()
                if limpa and not limpa.startswith("#"):
                    padroes.append(limpa)

    if inline:
        for item in re.split(r"(?:\r?\n|;;)", inline):
            limpa = item.strip()
            if limpa and not limpa.startswith("#"):
                padroes.append(limpa)

    return padroes


def compilar_padroes(padroes_customizados: list[str] | None = None) -> list[tuple[re.Pattern, str]]:
    """
    Compila regex patterns para redação.

    Padrões customizados entram PRIMEIRO: são regras do ambiente (formatos
    corporativos que o default não conhece) e têm a palavra final. Com o novo
    padrão composto de S-01 (`chave_com_password=`), um default genérico podia
    casar antes do custom e roubar o match (`[REDACTED:SENHA]` em vez de
    `[REDACTED:CUSTOM]`), escondendo qual regra redigiu.
    """
    padroes: list[tuple[re.Pattern, str]] = []

    if padroes_customizados:
        for p in padroes_customizados:
            try:
                padroes.append((re.compile(p, re.IGNORECASE), "custom"))
            except re.error:
                pass  # Ignora patterns inválidos

    padroes.extend(
        (re.compile(p, re.IGNORECASE), label) for p, label in PADROES_SENSIVEIS_DEFAULT
    )
    return padroes


def redatar_texto(texto: str, padroes: list[tuple[re.Pattern, str]] | None = None) -> tuple[str, list[str]]:
    """
    Remove dados sensíveis do texto.

    Returns:
        tuple: (texto_redatado, lista_de_labels_redatados)
    """
    if padroes is None:
        padroes = compilar_padroes()

    redacoes = []
    resultado = texto

    for pattern, label in padroes:
        matches = pattern.findall(resultado)
        if matches:
            # Se o pattern tem grupos, findall retorna tuplas; pega o grupo relevante
            if matches and isinstance(matches[0], tuple):
                # Para JWT, o grupo 1 é o token JWT
                redacoes.extend([label] * len(matches))
            else:
                redacoes.extend([label] * len(matches))
            resultado = pattern.sub(f"[REDACTED:{label.upper()}]", resultado)

    return resultado, redacoes