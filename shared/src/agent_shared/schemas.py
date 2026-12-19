"""
Shared Pydantic schemas for inter-agent communication.

All agents use these models for input/output validation.
"""
from datetime import UTC, datetime
from enum import Enum
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


def _agora_utc() -> datetime:
    """Retorna timestamp UTC timezone-aware (substitui datetime.utcnow deprecado - B-07)."""
    return datetime.now(UTC)


class Dominio(str, Enum):
    """Domínios técnicos conhecidos para classificação."""
    AIRFLOW = "airflow"
    KUBERNETES = "kubernetes"
    HADOOP = "hadoop"
    SPARK = "spark"
    KAFKA = "kafka"
    DATABASE = "database"
    NETWORK = "network"
    SECURITY = "security"
    UNKNOWN = "unknown"


class Severidade(str, Enum):
    """Severidade do incidente."""
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class StatusProcessamento(str, Enum):
    """Status do processamento pelo pipeline."""
    PENDING = "pending"
    REDACTED = "redacted"
    CLASSIFIED = "classified"
    ANALYZED = "analyzed"
    HANDOFF_SENT = "handoff_sent"
    FAILED = "failed"


class AgenteRole(str, Enum):
    """Roles RBAC para agentes."""
    REDATOR = "redator"
    TRIADOR = "triador"
    ESPECIALISTA = "especialista"
    HANDOFF = "handoff"


# ===================== Input/Output Models =====================

class BrutoInput(BaseModel):
    """
    Entrada bruta capturada (log, erro, stacktrace).

    ATENÇÃO: este conteúdo é o log ORIGINAL, antes da redação. Ele nunca deve
    ser persistido junto do record — o record é gravado no PVC compartilhado,
    onde qualquer agente leria o segredo que o Redator acabou de remover.
    Use `conteudo=None` e preencha `metadata["bruto_ref"]` com o caminho do
    arquivo bruto (que fica restrito ao produtor).
    """
    conteudo: str | None = Field(
        default=None,
        description="Log original NÃO redatado. Não persistir: use bruto_ref.",
    )
    fonte: str = Field(description="Origem: arquivo, stream, API, etc.")
    timestamp_captura: datetime = Field(default_factory=_agora_utc)
    metadata: dict = Field(default_factory=dict)


class LimpoOutput(BaseModel):
    """Saída do Redator: conteúdo sanitizado."""
    conteudo: str
    redacoes_aplicadas: list[str] = Field(default_factory=list)
    timestamp_redacao: datetime = Field(default_factory=_agora_utc)
    agente: Literal[AgenteRole.REDATOR] = AgenteRole.REDATOR


class ClassificacaoOutput(BaseModel):
    """Saída do Triador: classificação de domínio.

    Compatibilidade B-06: aceita tanto `ambiguo` (ASCII) quanto `ambíguo`
    (legado acentuado) na construção/desserialização e expõe a propriedade
    `ambiguo` em Python sem quebrar artefatos existentes no PVC.
    """
    model_config = ConfigDict(populate_by_name=True)

    dominio: Dominio
    confianca: float = Field(ge=0.0, le=1.0, description="0.0 a 1.0")
    severidade: Severidade = Severidade.MEDIUM
    tags: list[str] = Field(default_factory=list)
    ambíguo: bool = Field(
        default=False,
        validation_alias=AliasChoices("ambíguo", "ambiguo"),
        description="Requer especialista?",
    )
    timestamp_classificacao: datetime = Field(default_factory=_agora_utc)
    agente: Literal[AgenteRole.TRIADOR] = AgenteRole.TRIADOR
    limpo_id: str | None = Field(None, description="ID do limpo.txt processado")
    # Identidade do incidente, quando o texto veio de um alerta.
    #
    # Sem isto o título do handoff era só `[DOMÍNIO] Severidade` — todo alerta
    # saía como "🔴 [KUBERNETES] Critical", sem dizer QUAL componente quebrou.
    # Medido num alerta real do alloy: o operador não distinguia o pod, o nó ou
    # o próprio Alertmanager. O `alertname` já vinha nos labels e era descartado.
    alertname: str | None = Field(None, description="alertname do Alertmanager, se houver")
    componente: str | None = Field(
        None, description="Alvo do alerta (pod/nó/serviço), se identificável"
    )

    @property
    def ambiguo(self) -> bool:
        """Alias ASCII para o campo legado `ambíguo` (B-06)."""
        return self.ambíguo

    @ambiguo.setter
    def ambiguo(self, valor: bool) -> None:
        self.ambíguo = valor


class AnaliseEspecialistaOutput(BaseModel):
    """Saída do Especialista: causa raiz + solução."""
    causa_raiz: str
    solucao_sugerida: str
    acoes_imediatas: list[str] = Field(default_factory=list)
    acoes_preventivas: list[str] = Field(default_factory=list)
    referencias: list[str] = Field(default_factory=list, description="Links docs, runbooks")
    origem_analise: str | None = Field(default=None, description="Origem da análise (ex: LLM ou fallback estático)")
    timestamp_analise: datetime = Field(default_factory=_agora_utc)
    agente: Literal[AgenteRole.ESPECIALISTA] = AgenteRole.ESPECIALISTA
    classificacao_id: str | None = None


class HandoffPayload(BaseModel):
    """Payload para envio ao time (Jira, Slack, etc.)."""
    titulo: str
    descricao: str
    dominio: Dominio
    severidade: Severidade
    causa_raiz: str | None = None
    solucao_sugerida: str | None = None
    acoes_imediatas: list[str] = Field(default_factory=list)
    referencias: list[str] = Field(default_factory=list)
    origem_analise: str | None = None
    labels: list[str] = Field(default_factory=list)
    assignees: list[str] = Field(default_factory=list)
    timestamp_handoff: datetime = Field(default_factory=_agora_utc)
    agente: Literal[AgenteRole.HANDOFF] = AgenteRole.HANDOFF
    classificacao_id: str | None = None
    analise_id: str | None = None
    # Identidade do incidente (herdada da classificação). Sem isto o canal
    # recebia todo alerta com o mesmo título, sem dizer o que quebrou (B-24).
    alertname: str | None = None
    componente: str | None = None


# ===================== Pipeline Tracking =====================

class PipelineRecord(BaseModel):
    """Registro completo de uma execução do pipeline."""
    pipeline_id: str
    bruto: BrutoInput
    limpo: LimpoOutput | None = None
    classificacao: ClassificacaoOutput | None = None
    analise: AnaliseEspecialistaOutput | None = None
    handoff: HandoffPayload | None = None
    status: StatusProcessamento = StatusProcessamento.PENDING
    erro: str | None = None
    metadata: dict = Field(default_factory=dict)
    criado_em: datetime = Field(default_factory=_agora_utc)
    atualizado_em: datetime = Field(default_factory=_agora_utc)


# ===================== Config Models =====================

class AgentConfig(BaseModel):
    """Configuração base para qualquer agente."""
    role: AgenteRole
    input_path: str
    output_path: str
    s3_bucket: str | None = None
    loki_url: str | None = None
    kafka_brokers: str | None = None
    log_level: str = "INFO"
    max_retries: int = 3
    timeout_seconds: int = 300


class RedatorConfig(AgentConfig):
    role: Literal[AgenteRole.REDATOR] = AgenteRole.REDATOR
    padroes_customizados: list[str] = Field(default_factory=list)
    usar_trufflehog: bool = False


class TriadorConfig(AgentConfig):
    role: Literal[AgenteRole.TRIADOR] = AgenteRole.TRIADOR
    modelo_classificacao: str = "keyword"  # keyword, ml, llm
    threshold_confianca: float = 0.7
    palavras_chave_path: str | None = None


class EspecialistaConfig(AgentConfig):
    role: Literal[AgenteRole.ESPECIALISTA] = AgenteRole.ESPECIALISTA
    # False por padrão (plano de segurança, fase 0): "LLM desligado por
    # default" vale para a BIBLIOTECA, não só para os manifests k8s. Antes o
    # k8s/compose forçavam false, mas qualquer uso fora deles (make
    # run-pipeline, outro consumer do pacote) subia com LLM ligado — e a
    # análise ia, sem aprovação, ao provedor externo configurado.
    usar_llm: bool = False
    # Sem default de modelo: o provedor é escolha de ambiente, não da lib. Um
    # default como "gpt-4" mentia sobre o que roda e mascarava config ausente
    # (ver `_init_llm`: modelo vazio agora loga erro e não chama ninguém).
    modelo_llm: str = ""
    llm_base_url: str | None = None
    base_conhecimento_path: str | None = None
    # B-15: o default do SDK OpenAI é 10 MINUTOS com retry. Sem limite explícito,
    # um provedor lento segura a fila de incidentes por minutos. 60s cobre uma
    # análise curta e cai no fallback estático em vez de travar.
    llm_timeout_segundos: float = 60.0
    # Uma tentativa: retry do SDK multiplicaria o tempo de espera.
    llm_max_tentativas: int = 1


class HandoffConfig(AgentConfig):
    role: Literal[AgenteRole.HANDOFF] = AgenteRole.HANDOFF
    canais: list[Literal["jira", "slack", "email", "teams", "google_chat", "discord"]] = Field(
        default_factory=list
    )
    jira_project_key: str | None = None
    slack_webhook_url: str | None = None
    # Webhook de entrada do Google Chat:
    # https://chat.googleapis.com/v1/spaces/<space>/messages?key=...&token=...
    google_chat_webhook_url: str | None = None
    # Webhook do Discord (Server Settings -> Integrations -> Webhooks):
    # https://discord.com/api/webhooks/<id>/<token>
    discord_webhook_url: str | None = None