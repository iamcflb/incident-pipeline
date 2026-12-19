"""
Agente Triador - Implementação principal.

Classifica domínio usando:
1. Keyword matching (rápido, sem dependências)
2. ML opcional (scikit-learn) para maior precisão
"""
import argparse
import sys
from pathlib import Path

from agent_shared.schemas import (
    AgenteRole,
    ClassificacaoOutput,
    Dominio,
    PipelineRecord,
    Severidade,
    StatusProcessamento,
    TriadorConfig,
)
from agent_shared.utils import (
    atualizar_record_sidecar,
    carregar_json,
    gerar_pipeline_id,
    ler_pipeline_id,
    salvar_json,
    setup_logging,
)

logger = setup_logging("INFO", "triador")


# ===================== Keyword Patterns =====================

PALAVRAS_CHAVE_DOMINIO = {
    Dominio.AIRFLOW: [
        "airflow", "dag", "taskinstance", "scheduler", "webserver",
        "celeryexecutor", "localexecutor", "kubernetesexecutor",
        "xcom", "sensor", "operator", "hook", "pool", "queue",
        "airflow.cfg", "airflow.db", "metadata database",
    ],
    Dominio.KUBERNETES: [
        "kubernetes", "k8s", "kubectl", "pod", "deployment", "service",
        "ingress", "configmap", "secret", "namespace", "node",
        "kubelet", "kube-proxy", "apiserver", "etcd", "controller-manager",
        "scheduler", "cni", "csi", "rbac", "crb", "rolebinding",
        "helm", "chart", "release", "values.yaml", "kustomize",
        "crashloopbackoff", "oomkilled", "imagepullbackoff", "pending",
        "evicted", "containercreating", "runc", "containerd", "cri-o",
    ],
    Dominio.HADOOP: [
        "hadoop", "hdfs", "namenode", "datanode", "yarn", "resourcemanager",
        "nodemanager", "mapreduce", "hive", "hbase", "zookeeper",
        "hdfs dfs", "fsck", "block", "replication", "rack awareness",
    ],
    Dominio.SPARK: [
        "spark", "pyspark", "spark-submit", "spark-sql", "dataframe",
        "rdd", "driver", "executor", "shuffle", "partition",
        "broadcast", "accumulator", "checkpoint", "lineage",
        "spark.ui", "spark.history", "eventlog",
    ],
    Dominio.KAFKA: [
        "kafka", "zookeeper", "broker", "topic", "partition", "replica",
        "producer", "consumer", "consumer group", "offset", "lag",
        "kafka-connect", "kafka-streams", "ksql", "schema registry",
        "isr", "leader", "controller", "log.dirs",
    ],
    Dominio.DATABASE: [
        "postgresql", "postgres", "mysql", "mongodb", "redis", "cassandra",
        "elasticsearch", "sql", "query", "transaction", "deadlock",
        "connection pool", "slow query", "index", "vacuum", "analyze",
        "replication", "failover", "backup", "restore",
    ],
    Dominio.NETWORK: [
        "timeout", "connection refused", "connection reset", "dns",
        "tcp", "udp", "http", "https", "proxy", "load balancer",
        "firewall", "iptables", "network policy", "service mesh",
        "istio", "linkerd", "envoy", "tls", "ssl", "certificate",
    ],
    Dominio.SECURITY: [
        "unauthorized", "forbidden", "authentication", "authorization",
        "rbac", "certificate", "tls", "ssl", "vault", "secret",
        "encryption", "decryption", "audit", "compliance", "cis",
        "penetration", "vulnerability", "cve", "patch",
    ],
}

# Palavras que indicam severidade
PALAVRAS_SEVERIDADE = {
    Severidade.CRITICAL: [
        "critical", "fatal", "panic", "crash", "outage", "down",
        "data loss", "corruption", "unreachable", "unavailable",
    ],
    Severidade.HIGH: [
        "error", "fail", "failed", "exception", "timeout",
        "denied", "refused", "reject", "abort",
    ],
    Severidade.MEDIUM: [
        "warn", "warning", "retry", "degraded", "slow", "latency",
        "backlog", "queue", "pending",
    ],
    Severidade.LOW: [
        "info", "debug", "trace", "notice", "starting", "started",
        "completed", "success",
    ],
}


class TriadorAgent:
    """Agente responsável por classificar domínio de incidentes."""

    def __init__(self, config: TriadorConfig):
        self.config = config
        self.modelo = config.modelo_classificacao
        self.threshold = config.threshold_confianca
        self.palavras_chave: dict[Dominio, list[str]] = {
            dominio: list(palavras) for dominio, palavras in PALAVRAS_CHAVE_DOMINIO.items()
        }
        self._ml_model = None
        self._ml_vectorizer = None

        if config.palavras_chave_path:
            self._carregar_palavras_chave(config.palavras_chave_path)

        if self.modelo == "ml":
            self._init_ml()

    def _carregar_palavras_chave(self, path: str) -> None:
        """Mescla palavras-chave adicionais de um arquivo JSON (domínio -> lista)."""
        import json

        try:
            with open(path, encoding="utf-8") as f:
                extras = json.load(f)
            if not isinstance(extras, dict):
                return
            for dominio_str, palavras in extras.items():
                if not isinstance(palavras, list):
                    continue
                try:
                    dominio = Dominio(dominio_str)
                except ValueError:
                    continue
                existentes = self.palavras_chave.setdefault(dominio, [])
                for palavra in palavras:
                    termo = str(palavra).strip().lower()
                    if termo and termo not in existentes:
                        existentes.append(termo)
            logger.info(f"Palavras-chave customizadas carregadas: {path}")
        except Exception as e:
            logger.warning(f"Erro ao carregar palavras-chave customizadas: {e}")

    def _init_ml(self) -> None:
        """Inicializa modelo ML se disponível."""
        try:
            import importlib.util

            import joblib

            # Só há modelo se sklearn estiver instalado (extra "ml"); o import
            # em si não é usado, por isso a verificação por find_spec em vez
            # de importar os símbolos e deixá-los sem uso.
            if importlib.util.find_spec("sklearn") is None:
                raise ImportError("scikit-learn não instalado")

            # Tenta carregar modelo treinado
            model_path = Path(self.config.input_path).parent / "models" / "triador_model.joblib"
            vec_path = Path(self.config.input_path).parent / "models" / "triador_vectorizer.joblib"

            if model_path.exists() and vec_path.exists():
                self._ml_model = joblib.load(model_path)
                self._ml_vectorizer = joblib.load(vec_path)
                logger.info("Modelo ML carregado")
            else:
                logger.warning("Modelo ML não encontrado, usando keyword matching")
                self.modelo = "keyword"
        except ImportError:
            logger.warning("scikit-learn não instalado, usando keyword matching")
            self.modelo = "keyword"

    def _classificar_keyword(self, texto: str) -> tuple[Dominio, float, list[str]]:
        """Classifica usando keyword matching calibrado (B-11).

        A confiança considera (1) quantidade de termos distintos encontrados no
        domínio vencedor — sem punir domínios com vocabulário maior — e (2)
        separação em relação ao segundo colocado (empates viram ambíguos).
        """
        texto_lower = texto.lower()
        scores: dict[Dominio, int] = {}
        tags_encontradas: list[str] = []

        for dominio, palavras in self.palavras_chave.items():
            score = 0
            for palavra in palavras:
                if palavra.lower() in texto_lower:
                    score += 1
                    tags_encontradas.append(palavra)
            scores[dominio] = score

        # dict.fromkeys preserva a ordem e remove as repetidas: "scheduler"
        # está em duas listas e aparecia duas vezes nas tags.
        tags_encontradas = list(dict.fromkeys(tags_encontradas))

        if not scores or max(scores.values()) == 0:
            return Dominio.UNKNOWN, 0.0, []

        melhor_dominio = max(scores, key=lambda d: scores[d])
        max_score = scores[melhor_dominio]
        segundo_score = max(
            (s for d, s in scores.items() if d != melhor_dominio),
            default=0,
        )

        forca_hits = max_score / (max_score + 1.0)
        dominancia = 0.5 + 0.5 * (max_score / (max_score + segundo_score))
        confianca = round(min(forca_hits * dominancia, 1.0), 4)

        return melhor_dominio, confianca, tags_encontradas

    def _classificar_ml(self, texto: str) -> tuple[Dominio, float, list[str]]:
        """Classifica usando modelo ML."""
        if not self._ml_model or not self._ml_vectorizer:
            return self._classificar_keyword(texto)

        try:
            X = self._ml_vectorizer.transform([texto])
            probas = self._ml_model.predict_proba(X)[0]
            classes = self._ml_model.classes_

            idx_max = probas.argmax()
            confianca = float(probas[idx_max])
            dominio_str = classes[idx_max]

            try:
                dominio = Dominio(dominio_str)
            except ValueError:
                dominio = Dominio.UNKNOWN

            return dominio, confianca, []
        except Exception as e:
            logger.warning(f"Erro no modelo ML: {e}, fallback para keyword")
            return self._classificar_keyword(texto)

    def _determinar_severidade(self, texto: str) -> Severidade:
        """Determina severidade baseada em palavras-chave."""
        texto_lower = texto.lower()

        for severidade, palavras in PALAVRAS_SEVERIDADE.items():
            for palavra in palavras:
                if palavra.lower() in texto_lower:
                    return severidade

        return Severidade.MEDIUM

    @staticmethod
    def _extrair_campo(texto: str, campo: str) -> str | None:
        """Extrai `campo=valor` das linhas de rótulo do Alertmanager.

        Deliberadamente simples: os rótulos vêm de `k=v` separados por espaço,
        numa linha só, gerados por `formatar_alertmanager` no ingest. Não é
        parser genérico de log — é contrato entre o ingest e o triador.
        """
        for linha in texto.splitlines():
            for par in linha.split():
                if par.startswith(f"{campo}="):
                    valor = par.split("=", 1)[1].strip('"')
                    return valor or None
        return None

    def processar(self, arquivo_limpo: str | Path) -> ClassificacaoOutput:
        """
        Processa arquivo limpo e gera classificação.

        Args:
            arquivo_limpo: Caminho para limpo.txt ou limpo.record.json

        Returns:
            ClassificacaoOutput com domínio, severidade, confiança
        """
        entrada_path = Path(arquivo_limpo)

        logger.info(f"Iniciando triagem: {entrada_path}")

        # Carrega conteúdo (pode ser .txt ou .record.json)
        if entrada_path.suffix == ".json":
            record = carregar_json(entrada_path, PipelineRecord)
            # O bruto não é persistido (carregaria segredos); só usamos o limpo.
            conteudo = record.limpo.conteudo if record.limpo else (record.bruto.conteudo or "")
            pipeline_id = record.pipeline_id
        else:
            conteudo = entrada_path.read_text(encoding="utf-8")
            # B-03: herda o id do record sidecar. Antes gerava um id NOVO a
            # partir do conteúdo limpo, e o limpo_id nunca casava com o
            # pipeline_id do record — a correlação entre etapas não fechava.
            pipeline_id = ler_pipeline_id(entrada_path) or gerar_pipeline_id(conteudo)

        # Classifica domínio
        if self.modelo == "ml":
            dominio, confianca, tags = self._classificar_ml(conteudo)
        else:
            dominio, confianca, tags = self._classificar_keyword(conteudo)

        # Determina severidade
        severidade = self._determinar_severidade(conteudo)

        # Verifica se é ambíguo
        ambíguo = confianca < self.threshold

        # Identidade do incidente, extraída do texto formatado pelo ingest.
        #
        # O Alertmanager chega como:
        #   ALERTMANAGER status=firing receiver=default
        #   [FIRING] KubePodCrashLooping severity=critical alertname=... pod=alloy-zk85j
        #
        # O `alertname` e o `pod` estavam disponíveis e eram descartados, então
        # o título do handoff era só `[KUBERNETES] Critical` — todo alerta
        # idêntico, sem dizer o que quebrou. Ver B-24.
        alertname = self._extrair_campo(conteudo, "alertname")
        componente = (
            self._extrair_campo(conteudo, "pod")
            or self._extrair_campo(conteudo, "node")
            or self._extrair_campo(conteudo, "service")
            or self._extrair_campo(conteudo, "job")
        )

        # Cria output
        classificacao = ClassificacaoOutput(
            dominio=dominio,
            confianca=confianca,
            severidade=severidade,
            tags=tags,
            ambíguo=ambíguo,
            limpo_id=pipeline_id,
            alertname=alertname,
            componente=componente,
        )

        logger.info(f"Classificação: {dominio.value} (confiança: {confianca:.2f}, severidade: {severidade.value}, ambíguo: {ambíguo})")

        # Salva classificação
        saida_path = entrada_path.with_name(f"{entrada_path.stem}.classificacao.json")
        salvar_json(saida_path, classificacao)

        # Atualiza o record sidecar (B-03). Antes isto só rodava quando a
        # entrada era .json — e o watcher sempre passa .txt, então o record
        # ficava congelado em "redacted" para sempre. Pior: quando rodava,
        # salvava em cima do próprio arquivo de entrada.
        atualizar_record_sidecar(
            entrada_path,
            status=StatusProcessamento.CLASSIFIED,
            classificacao=classificacao,
        )

        return classificacao


def run_triador(
    arquivo_limpo: str,
    config: TriadorConfig | None = None
) -> ClassificacaoOutput:
    """Função de conveniência para executar o triador."""
    if config is None:
        config = TriadorConfig(
            role=AgenteRole.TRIADOR,
            input_path=arquivo_limpo,
            output_path=arquivo_limpo.replace(".txt", ".classificacao.json")
        )

    agent = TriadorAgent(config)
    return agent.processar(arquivo_limpo)


def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="Agente Triador - Classifica domínio de incidentes")
    parser.add_argument("entrada", help="Arquivo limpo (limpo.txt ou .record.json)")
    parser.add_argument("--config", help="Arquivo de configuração JSON")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--modelo", choices=["keyword", "ml"], default="keyword", help="Modelo de classificação")
    parser.add_argument("--threshold", type=float, default=0.7, help="Threshold de confiança para ambíguo")

    args = parser.parse_args()

    global logger
    logger = setup_logging(args.log_level, "triador")

    config = None
    if args.config:
        import json
        with open(args.config) as f:
            config_data = json.load(f)
        config = TriadorConfig(**config_data)
    else:
        config = TriadorConfig(
            role=AgenteRole.TRIADOR,
            input_path=args.entrada,
            output_path=args.entrada.replace(".txt", ".classificacao.json"),
            modelo_classificacao=args.modelo,
            threshold_confianca=args.threshold,
            log_level=args.log_level
        )

    try:
        resultado = run_triador(args.entrada, config)
        print(f"✅ Classificação: {resultado.dominio.value}")
        print(f"   Confiança: {resultado.confianca:.2f}")
        print(f"   Severidade: {resultado.severidade.value}")
        print(f"   Ambíguo: {resultado.ambíguo}")
        print(f"   Tags: {', '.join(resultado.tags) if resultado.tags else 'nenhuma'}")
        return 0
    except Exception as e:
        logger.error(f"Falha na triagem: {e}")
        print(f"❌ Erro: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())