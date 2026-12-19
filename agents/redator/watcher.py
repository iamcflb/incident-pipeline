#!/usr/bin/env python3
# ruff: noqa: I001  (sys.path.insert precisa preceder os imports locais)
"""
Watcher do Redator: /data/in/bruto*.txt -> /data/out/*_limpo.txt

Estado de idempotência em /data/.state/processed-redator.json.
"""
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, "/app/agents/redator/src")

from redator.main import RedatorAgent

from agent_shared.schemas import AgenteRole, RedatorConfig
from agent_shared.utils import carregar_padroes_customizados
from agent_shared.watcher import rodar_watcher

logging.basicConfig(
    level=logging.INFO,
    format='{"timestamp": "%(asctime)s", "level": "%(levelname)s", "agent": "redator-watcher", "message": "%(message)s"}'
)
logger = logging.getLogger("redator-watcher")

IN_DIR = Path(os.getenv("INPUT_PATH", "/data/in"))
OUT_DIR = Path(os.getenv("OUTPUT_PATH", "/data/out"))
STATE_DIR = Path(os.getenv("STATE_PATH", "/data/.state"))
PADROES_CUSTOMIZADOS = carregar_padroes_customizados(
    caminho=os.getenv("PADROES_CUSTOMIZADOS_PATH"),
    inline=os.getenv("PADROES_CUSTOMIZADOS"),
)

agente = RedatorAgent(
    RedatorConfig(
        role=AgenteRole.REDATOR,
        input_path=str(IN_DIR),
        output_path=str(OUT_DIR),
        padroes_customizados=PADROES_CUSTOMIZADOS,
        log_level="INFO",
    )
)


def processar(bruto_path: Path) -> None:
    limpo_path = OUT_DIR / f"{bruto_path.stem}_limpo.txt"
    agente.processar(bruto_path, limpo_path)


def apagar_bruto_se_publicado(bruto_path: Path) -> None:
    """
    Apaga o bruto após o `_limpo.txt` publicado (fase 1.2.1 do plano, S-02).

    O bruto contém os segredos que a redação removeu — é o artefato mais
    sensível do PVC. Ficava em `/data/in` para sempre (retention_days=0), ao
    alcance de qualquer agente e de `kubectl exec`. A cópia segura agora é o
    `_limpo.txt`; sem o bruto, o estado de idempotência mantém o arquivo fora
    da fila. Falha ao apagar NÃO falha o processamento (o limpo já está fora).
    """
    try:
        bruto_path.unlink(missing_ok=True)
        logger.info("bruto apagado após redação: %s", bruto_path.name)
    except OSError as e:
        logger.warning("não apaguei o bruto %s: %s (retém em /data/in)", bruto_path, e)


def quarentena(bruto_path: Path) -> Path:
    """
    Move bruto com falha para quarentena (fase 1.2.2 do plano de segurança).

    Em falha de processamento o bruto não pode continuar em `/data/in` (dir
    que todos os agentes leem) nem ser apagado (única cópia para diagnóstico).
    Vai para `<STATE_DIR>/quarentena/`, expirado pelo `limpar_quarentena`.
    """
    destino_dir = STATE_DIR / "quarentena"
    destino_dir.mkdir(parents=True, exist_ok=True)
    destino = destino_dir / bruto_path.name
    try:
        os.replace(bruto_path, destino)
    except OSError:
        # PVC instável: melhor deixar em /data/in (o watcher retenta) do que perder.
        return bruto_path
    logger.info("bruto em quarentena: %s -> %s", bruto_path, destino)
    return destino


def limpar_quarentena(retention_days: float, agora: float | None = None) -> int:
    """Expira arquivos em quarentena. `retention_days <= 0` mantém para sempre."""
    if retention_days <= 0:
        return 0
    from agent_shared.retention import limpar_arquivos_antigos

    return limpar_arquivos_antigos(STATE_DIR / "quarentena", retention_days, agora=agora)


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
        agent_name="redator",
        diretorio=IN_DIR,
        padrao="bruto*.txt",
        processar=processar,
        estado_path=STATE_DIR / "processed-redator.json",
        porta_health=int(os.getenv("HEALTH_PORT", "8080")),
        retention_days=_retention_days(),
        ao_concluir=apagar_bruto_se_publicado,
        logger=logger,
    )


if __name__ == "__main__":
    main()
