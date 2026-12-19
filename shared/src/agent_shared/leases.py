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
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Desde que existe renovação em thread (`_RenovadorLease` no watcher), este valor
# é o tempo de DETECÇÃO de pod morto, não o de processamento: o dono vivo renova
# a cada ttl/3. Era 600s quando não havia renovação, e um rollout deixava o
# incidente parado 10 min (medido: "falta 339s" com o agente vivo e ocioso).
# 60s dá 3 renovações de folga para uma análise de LLM de ~45s e libera o
# arquivo em <=60s após a morte.
TTL_LEASE_DEFAULT = 60

# Janela de criação do lease: entre o `mkdir` e a gravação do `dono.json` há
# milissegundos, mas um leitor concorrente que olhar exatamente nessa fresta vê
# um diretório sem dono. Antes este caso era tratado como "expirado na hora" —
# o que deixava OUTRA réplica tomar o lease enquanto o dono legítimo ainda
# processava (duplicata com lease aparentemente saudável). Agora um diretório
# sem `dono.json` só é considerado órfão após esta carência, medida pelo mtime.
# Um pod que morreu nessa fresta custa no máximo este atraso para UM arquivo.
CARENCIA_SEM_DONO_DEFAULT = 5.0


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

    def __init__(self, caminho: Path, dono: str):
        self.caminho = caminho
        self.dono = dono
        self.liberado = False

    # ---- Item 2/3: liberar e persistir dono -------------------------------

    def liberar(self) -> None:
        """Remove o lease. Idempotente: pode ser chamado mais de uma vez.

        Só apaga se ainda for o dono registrado. Um `Lease` cujo dono difere
        do `dono.json` vigente (ex.: objeto renascido de um limpador, ou um
        chamador que pegou o caminho errado) não apaga: sem esta checagem, um
        pod derrubava o lease de outro no meio do processamento e o arquivo
        ficava desprotegido até a próxima varredura — duplicata garantida.
        """
        if self.liberado:
            return
        dados = self._ler_dono_seguro()
        if dados and dados.get("dono") not in (None, self.dono):
            # O lease agora pertence a outro pod (expirou, foi tomado e
            # regravado). Não é nosso: não apagamos.
            self.liberado = True
            return
        self.liberado = True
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

    def renovar(self, registro: "RegistroLeases") -> bool:
        """
        Estende o TTL do lease para o dono atual (deve ser nós mesmos).

        Recebe o `RegistroLeases` que criou este lease (é dele o ttl e o método
        de gravação). Devolve True quando renovado. False quando o lease não é
        mais nosso (expirou e foi tomado por outra réplica): quem chama deve
        parar o processamento — o efeito externo dele pode ser duplicado.
        """
        dados = self._ler_dono_seguro()
        if not dados or dados.get("dono") != self.dono:
            return False
        try:
            registro._gravar_dono(
                self.caminho,
                str(dados.get("chave", "")),
                desde_original=str(dados.get("desde", "")),
            )
        except OSError:
            return False
        return True

    def _ler_dono_seguro(self) -> dict[str, Any]:
        try:
            dados = json.loads((self.caminho / "dono.json").read_text(encoding="utf-8"))
            return dados if isinstance(dados, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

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

    def __init__(
        self,
        diretorio: str | Path,
        ttl: int = TTL_LEASE_DEFAULT,
        carencia_sem_dono: float = CARENCIA_SEM_DONO_DEFAULT,
    ):
        self.diretorio = Path(diretorio)
        self.ttl = ttl
        self.carencia_sem_dono = carencia_sem_dono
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

        O perdedor da disputa por rename recebe None: devolver Lease a quem
        não conseguiu tomar o lease era o bug das réplicas paralelas.
        """
        caminho = self._caminho_lease(chave)
        self.diretorio.mkdir(parents=True, exist_ok=True)

        try:
            # mkdir atômico: o vencedor cria, os demais recebem FileExistsError.
            caminho.mkdir()
            self._gravar_dono(caminho, chave)
            return Lease(caminho, self.dono)
        except FileExistsError:
            pass

        # Lease existe. Pode ser (a) nosso, de uma tentativa anterior que não
        # liberou, (b) de outro pod ainda trabalhando, (c) expirado.
        dados = self._ler_dono(caminho)
        if dados.get("dono") == self.dono:
            # Reentrância: a varredura pega o arquivo de novo antes de
            # liberarmos? Não deveria acontecer, mas tratar como nosso evita
            # travar em si mesmo.
            return Lease(caminho, self.dono)

        if not self._expirado(caminho, dados):
            return None  # outra réplica está trabalhando: deixa para ela

        # Expirado: assume o lease. A remoção não é atômica entre dois pods que
        # decidem ao mesmo tempo — então usamos rename para "tomar" o dir velho.
        if not self._tomar_lease_expirado(caminho, chave):
            # Outro pod venceu a disputa: ele é o dono agora. Devolver Lease
            # aqui fazia as duas réplicas processarem em paralelo.
            return None
        return Lease(caminho, self.dono)

    # ---- internos ---------------------------------------------------------

    def _gravar_dono(
        self,
        caminho: Path,
        chave: str,
        desde_original: str = "",
    ) -> None:
        info = {
            "dono": self.dono,
            "chave": chave,
            "desde": desde_original or datetime.now(UTC).isoformat(),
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

    def _expirado(self, caminho: Path, dados: dict[str, Any]) -> bool:
        """
        Lease sem `dono.json`: pode ser (a) a fresta de criação de um pod vivo
        ou (b) órfão de um pod morto na fresta. Decide pela carência no mtime —
        tratar como expirado na hora entregava o arquivo a duas réplicas.
        """
        if not dados:
            try:
                idade = time.time() - caminho.stat().st_mtime
            except OSError:
                return False  # o diretório sumiu: não é nosso para tomar
            return idade > self.carencia_sem_dono
        try:
            return time.time() > float(dados.get("expira_em", 0))
        except (TypeError, ValueError):
            return True

    def _tomar_lease_expirado(self, caminho: Path, chave: str) -> bool:
        """
        Toma um lease expirado sem corrida entre dois pods.

        `os.rename` do diretório para um nome único de descarte é atômico: só
        um pod consegue renomear aquele caminho; o outro recebe
        FileNotFoundError e — agora — devolve None em `reivindicar`, em vez de
        receber Lease e processar junto com o vencedor.

        Devolve True quando o lease foi tomado (caminho criado e dono gravado).
        """
        descarte = caminho.with_name(f"{caminho.name}.expirado.{os.getpid()}.{time.time_ns()}")
        try:
            os.rename(caminho, descarte)
        except FileNotFoundError:
            # Outro pod tomou primeiro. Ele é o novo dono — não nós.
            return False
        except OSError:
            return False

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
            return True
        except FileExistsError:
            return False  # outro pod chegou antes: ele é o dono agora
        except OSError:
            return False

    def limpar_expirados(self) -> int:
        """
        Remove leases expirados que sobraram (pods mortos). Devolve quantos.

        Chamado periodicamente pelo watcher: sem isso, um lease de um pod que
        morreu ocuparia espaço até alguém tentar o mesmo arquivo. Lease sem
        `dono.json` só é removido após a carência (pode estar em criação).
        """
        removidos = 0
        if not self.diretorio.exists():
            return 0
        for caminho in self.diretorio.iterdir():
            if not caminho.is_dir():
                continue
            if self._expirado(caminho, self._ler_dono(caminho)):
                with Lease(caminho, self.dono) as lease:
                    lease.liberar()
                removidos += 1
        return removidos
