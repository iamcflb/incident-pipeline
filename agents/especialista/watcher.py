#!/usr/bin/env python3
# ruff: noqa: I001  (sys.path.insert precisa preceder os imports locais)
"""
Watcher do Especialista: *.classificacao.json com ambíguo=true -> *.analise.json

O handoff só envia depois que esta análise existir (ver watcher do handoff),
por isso a ordem do pipeline é garantida mesmo com os agentes em pods distintos.
Estado: /data/.state/processed-especialista.json
"""
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, "/app/agents/especialista/src")

from especialista.main import EspecialistaAgent

from agent_shared.schemas import AgenteRole, EspecialistaConfig
from agent_shared.watcher import rodar_watcher

logging.basicConfig(
    level=logging.INFO,
    format='{"timestamp": "%(asctime)s", "level": "%(levelname)s", "agent": "especialista-watcher", "message": "%(message)s"}'
)
logger = logging.getLogger("especialista-watcher")

DATA_DIR = Path(os.getenv("OUTPUT_PATH", "/data/out"))
STATE_DIR = Path(os.getenv("STATE_PATH", "/data/.state"))

agente = EspecialistaAgent(
    EspecialistaConfig(
        role=AgenteRole.ESPECIALISTA,
        input_path=str(DATA_DIR),
        output_path=str(DATA_DIR),
        usar_llm=os.getenv("USAR_LLM", "false").lower() == "true",
        modelo_llm=os.getenv("MODELO_LLM", ""),
        llm_base_url=os.getenv("LLM_BASE_URL") or None,
        base_conhecimento_path=os.getenv("BASE_CONHECIMENTO_PATH") or None,
        # B-15: limite explícito. Default do SDK é 10min com retry — segura a
        # fila de incidentes quando o provedor demora.
        # B-15: aceita o nome em inglês (padrão do projeto) e o antigo em
        # português, para não quebrar deploy que já use qualquer um dos dois.
        llm_timeout_segundos=float(
            os.getenv("LLM_TIMEOUT_SECONDS", os.getenv("LLM_TIMEOUT_SEGUNDOS", "60"))
        ),
        llm_max_tentativas=int(
            os.getenv("LLM_MAX_RETRIES", os.getenv("LLM_MAX_TENTATIVAS", "1"))
        ),
        log_level="INFO",
    )
)


def eh_ambiguo(classif_path: Path) -> bool:
    with open(classif_path, encoding="utf-8") as f:
        dados = json.load(f)
    return dados.get("ambíguo") is True


def _retention_days() -> float:
    """Dias de retenção dos artefatos no diretório observado.

    `retention_days=0` desliga a poda (default seguro: nunca apaga nada sem
    configuração explícita). `RETENTION_DAYS` é lida aqui porque o parâmetro
    existia em `rodar_watcher` mas nunca era passado por nenhum watcher — ou
    seja, a retenção do PVC não tinha como ser ligada em produção.
    """
    try:
        return float(os.getenv("RETENTION_DAYS", "0"))
    except ValueError:
        logger.warning("RETENTION_DAYS inválido; retenção desligada")
        return 0.0


def main() -> None:
    rodar_watcher(
        agent_name="especialista",
        diretorio=DATA_DIR,
        padrao="*.classificacao.json",
        processar=agente.processar,
        estado_path=STATE_DIR / "processed-especialista.json",
        deve_processar=eh_ambiguo,
        porta_health=int(os.getenv("HEALTH_PORT", "8080")),
        retention_days=_retention_days(),
        logger=logger,
    )


if __name__ == "__main__":
    main()
