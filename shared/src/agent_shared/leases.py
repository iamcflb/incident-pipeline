"""
Reivindicação atômica de trabalho entre réplicas (resolve B-01).

O problema: os watchers varrem o mesmo PVC. Com 2+ réplicas do mesmo agente,
duas delas veem o mesmo arquivo, ambas acham que ninguém processou, e ambas
chamam o canal de saída — dois tickets no Jira, duas mensagens no Slack.

A solução é um *lease* por arquivo, materializado como um diretório criado por
`os.mkdir`. `mkdir` é atômico no filesystem: entre N processos concorrentes,
exatamente um recebe sucesso e os demais recebem `FileExistsError`. Não
precisa de Kafka, de banco nem de lock distribuído — o PVC já é o ponto de
coordenação que temos.

O lease tem que ser liberado: se o pod morre no meio do processamento, o
diretório ficaria para sempre e o arquivo nunca seria reprocessado. Por isso o
lease expira (`ttl`). Um lease expirado é reivindicável por outro pod, e a
mensagem no `dono` é o que permite diagnóstico ("quem pegou e não terminou").
"""
import json
import os
import socket
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# TTL do lease. Desde que o heartbeat existe (2026-12-19), este valor é o tempo
# de DETECÇÃO de pod morto, não o tempo de processamento: o dono vivo renova a
# cada ttl/3. Era 600s quando não havia renovação, e um rollout deixava o
# incidente parado 10 min ("falta 339s" medido). 60s dá 3 renovações de folga
# para uma análise de LLM de ~45s e libera o arquivo em <=60s após a morte.
TTL_LEASE_DEFAULT = 60


def _identidade() -> str:
    """
    Identidade única do dono do lease.

    hostname + pid identifica o pod, mas dois RegistroLeases no MESMO processo
    teriam a mesma identidade — e aí um consideraria o lease do outro como
    "meu" (reentrância falsa), deixando os dois processarem. O sufixo único
    por instância resolve isso e continua legível para diagnóstico.
    """
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class Lease:
    """Diretório de lease para uma chave. Use como context manager."""

    def __init__(self, caminho: Path, dono: str, chave: str = "", ttl: int = 0):
        self.caminho = caminho
        self.dono = dono
        self.chave = chave
        # ttl > 0 liga o heartbeat: renovação periódica enquanto o trabalho roda.
        self.ttl = ttl
        self.liberado = False
        self._parar = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- Item 2/3: liberar e persistir dono -------------------------------

    def iniciar_heartbeat(self) -> None:
        """Renova `expira_em` periodicamente enquanto o lease estiver ativo.

        POR QUE ISTO EXISTE (bug medido em 2026-12-19)
            O TTL de 600s protegia a exclusão mas punha o incidente em espera
            quando o dono morria: o pod novo não podia reivindicar até expirar.
            Medido num rollout: `falta 339s` de espera, agente vivo e parado.

            Reduzir o TTL sozinho quebraria o B-01: uma chamada de LLM levou 45s
            e uma análise pode passar de 60s; TTL curto deixaria outra réplica
            pegar o mesmo arquivo no meio, duplicando o ticket.

            Com heartbeat, o TTL pode ser curto (padrão 60s) e o dono VIVO o
            renova a cada ttl/3 — 20s. Se o processo morre, a renovação para e
            o lease expira no TTL, não em 10 minutos.
        """
        if self.ttl <= 0 or self._thread is not None:
            return
        intervalo = max(1.0, self.ttl / 3.0)

        def _renovar() -> None:
            while not self._parar.wait(intervalo):
                if self.liberado:
                    return
                if not self._reescrever():
                    return

        self._thread = threading.Thread(
            target=_renovar, name=f"lease-heartbeat:{self.caminho.name[:8]}", daemon=True
        )
        self._thread.start()

    def _reescrever(self) -> bool:
        """Atualiza `expira_em` no arquivo de dono. False se o lease sumiu."""
        dados: dict[str, Any] = {
            "dono": self.dono,
            "chave": self.chave,
            "desde": datetime.now(UTC).isoformat(),
            "expira_em": time.time() + self.ttl,
        }
        try:
            fd, tmp = tempfile.mkstemp(dir=str(self.caminho), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(dados, f, ensure_ascii=False)
                os.replace(tmp, self.caminho / "dono.json")
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            return True
        except (FileNotFoundError, OSError):
            # O diretório foi tomado por outro pod (lease expirado). Parar de
            # renovar é o certo: não somos mais donos.
            return False

    def liberar(self) -> None:
        """Remove o lease. Idempotente: pode ser chamado mais de uma vez."""
        if self.liberado:
            return
        self.liberado = True
        # Para o heartbeat ANTES de remover: senão ele recriaria dono.json
        # num diretório já apagado.
        self._parar.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        # rm -rf do diretório de lease (só contém o arquivo de dono).
        try:
            for filho in self.caminho.iterdir():
                filho.unlink(missing_ok=True)
            self.caminho.rmdir()
        except FileNotFoundError:
            pass  # outro pod já limpou (lease expirado e removido)
        except OSError:
            # Não é fatal: o lease expira pelo TTL de qualquer forma.
            pass

    def __enter__(self) -> "Lease":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.liberar()


class RegistroLeases:
    """
    Emite leases por chave, com TTL, num diretório dentro do PVC compartilhado.

    Uso:
        leases = RegistroLeases("/data/.leases/handoff", ttl=600)
        with leases.reivindicar(chave) as lease:
            if lease is None:
                continue          # outra réplica está com o arquivo
            ... processa ...
        # saiu do with: lease liberado, ou expirado se o processo morreu
    """

    def __init__(self, diretorio: str | Path, ttl: int = TTL_LEASE_DEFAULT):
        self.diretorio = Path(diretorio)
        self.ttl = ttl
        self.dono = _identidade()

    def _caminho_lease(self, chave: str) -> Path:
        # A chave é "nome|hash"; hash hex é seguro, mas o nome pode ter
        # caracteres incômodos. Um hash do todo evita path traversal e
        # mantém o nome do diretório legível o suficiente para debug.
        import hashlib

        digest = hashlib.sha256(chave.encode("utf-8")).hexdigest()[:32]
        return self.diretorio / digest

    def reivindicar(self, chave: str) -> Lease | None:
        """
        Tenta reivindicar `chave`. Devolve o Lease (mesmo se já era nosso) ou
        None quando outra réplica está processando um lease ainda válido.
        """
        caminho = self._caminho_lease(chave)
        self.diretorio.mkdir(parents=True, exist_ok=True)

        try:
            # mkdir atômico: o vencedor cria, os demais recebem FileExistsError.
            caminho.mkdir()
            self._gravar_dono(caminho, chave)
            lease = Lease(caminho, self.dono, chave, self.ttl)
            lease.iniciar_heartbeat()
            return lease
        except FileExistsError:
            pass

        # Lease existe. Pode ser (a) nosso, de uma tentativa anterior que não
        # liberou, (b) de outro pod ainda trabalhando, (c) expirado.
        dados = self._ler_dono(caminho)
        if dados.get("dono") == self.dono:
            # Reentrância: a varredura pega o arquivo de novo antes de
            # liberarmos? Não deveria acontecer, mas tratar como nosso evita
            # travar em si mesmo.
            lease = Lease(caminho, self.dono, chave, self.ttl)
            lease.iniciar_heartbeat()
            return lease

        if not self._expirado(dados):
            return None  # outra réplica está trabalhando: deixa para ela

        # Expirado: assume o lease. A remoção não é atômica entre dois pods que
        # decidem ao mesmo tempo — então usamos rename para "tomar" o dir velho.
        self._tomar_lease_expirado(caminho, chave)
        lease = Lease(caminho, self.dono, chave, self.ttl)
        lease.iniciar_heartbeat()
        return lease

    # ---- internos ---------------------------------------------------------

    def _gravar_dono(self, caminho: Path, chave: str) -> None:
        info = {
            "dono": self.dono,
            "chave": chave,
            "desde": datetime.now(UTC).isoformat(),
            "expira_em": time.time() + self.ttl,
        }
        # Escrita atômica: um leitor concorrente nunca vê o dono pela metade.
        fd, tmp = tempfile.mkstemp(dir=str(caminho), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False)
            os.replace(tmp, caminho / "dono.json")
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _ler_dono(self, caminho: Path) -> dict[str, Any]:
        try:
            dados = json.loads((caminho / "dono.json").read_text(encoding="utf-8"))
            return dados if isinstance(dados, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            # Sem arquivo de dono: o criador pode ter morrido entre o mkdir e
            # a escrita. Tratar como expirado imediatamente, senão o arquivo
            # ficaria travado até o TTL.
            return {}

    def _expirado(self, dados: dict[str, Any]) -> bool:
        if not dados:
            return True
        try:
            return time.time() > float(dados.get("expira_em", 0))
        except (TypeError, ValueError):
            return True

    def _tomar_lease_expirado(self, caminho: Path, chave: str) -> None:
        """
        Toma um lease expirado sem corrida entre dois pods.

        `os.rename` do diretório para um nome único de descarte é atômico: só
        um pod consegue renomear aquele caminho; o outro recebe
        FileNotFoundError e desiste nesta rodada. Depois do rename, o caminho
        original está livre e quem renomeou cria o seu.
        """
        descarte = caminho.with_name(f"{caminho.name}.expirado.{os.getpid()}.{time.time_ns()}")
        try:
            os.rename(caminho, descarte)
        except FileNotFoundError:
            # Outro pod tomou primeiro. Não é erro; ele é o novo dono.
            return
        except OSError:
            return

        # Limpa o descarte e cria o lease novo. Se falhar, o caminho fica
        # livre e a próxima varredura reivindica normalmente.
        try:
            for filho in descarte.iterdir():
                filho.unlink(missing_ok=True)
            descarte.rmdir()
        except OSError:
            pass

        try:
            caminho.mkdir()
            self._gravar_dono(caminho, chave)
        except FileExistsError:
            pass  # outro pod chegou antes: ele é o dono agora
        except OSError:
            pass

    def limpar_expirados(self) -> int:
        """
        Remove leases expirados que sobraram (pods mortos). Devolve quantos.

        Chamado periodicamente pelo watcher: sem isso, um lease de um pod que
        morreu ocuparia espaço até alguém tentar o mesmo arquivo.
        """
        removidos = 0
        if not self.diretorio.exists():
            return 0
        for caminho in self.diretorio.iterdir():
            if not caminho.is_dir():
                continue
            if self._expirado(self._ler_dono(caminho)):
                with Lease(caminho, self.dono) as lease:
                    lease.liberar()
                removidos += 1
        return removidos
