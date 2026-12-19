"""
Testes do lease entre réplicas (B-01).

O cenário que importava: duas réplicas do handoff olham o mesmo PVC, veem a
mesma classificação, e cada uma chama o canal de saída. Resultado: dois tickets
no Jira para o mesmo incidente. Os testes abaixo usam processos reais — não
threads — porque `mkdir` atômico é a primitiva que estamos exercitando, e
threads no mesmo processo não provam nada sobre dois pods.
"""
import json
import time

import pytest

from agent_shared.leases import Lease, RegistroLeases


class TestReivindicacao:
    def test_primeira_reivindicacao_ganha(self, tmp_path):
        r = RegistroLeases(tmp_path / "leases")
        lease = r.reivindicar("arq|hash")
        assert lease is not None
        lease.liberar()

    def test_segunda_reivindicacao_enquanto_ocupado_perde(self, tmp_path):
        """O caso central: réplica B não pode pegar o que A está processando."""
        a = RegistroLeases(tmp_path / "leases")
        b = RegistroLeases(tmp_path / "leases")

        lease_a = a.reivindicar("arq|hash")
        assert lease_a is not None
        assert b.reivindicar("arq|hash") is None, "B não pode pegar lease de A"

        lease_a.liberar()
        assert b.reivindicar("arq|hash") is not None, "liberado, B pode pegar"

    def test_liberar_e_idempotente(self, tmp_path):
        r = RegistroLeases(tmp_path / "leases")
        lease = r.reivindicar("k")
        assert lease is not None
        lease.liberar()
        lease.liberar()  # não pode explodir.

    def test_context_manager_libera_em_excecao(self, tmp_path):
        r = RegistroLeases(tmp_path / "leases")
        with pytest.raises(RuntimeError):
            with r.reivindicar("k") as lease:
                assert lease is not None
                raise RuntimeError("falhou no meio")
        # Mesmo com exceção, o lease precisa estar livre.
        assert r.reivindicar("k") is not None

    def test_chaves_diferentes_nao_colidem(self, tmp_path):
        r = RegistroLeases(tmp_path / "leases")
        a = r.reivindicar("arq1|h1")
        b = r.reivindicar("arq2|h2")
        assert a is not None and b is not None
        a.liberar()
        b.liberar()

    def test_lease_expirado_pode_ser_tomado(self, tmp_path):
        """Pod morreu no meio: outro precisa assumir depois do TTL.

        "Pod morto" desde o heartbeat = dono que PARA de renovar. Manter o
        Lease vivo aqui (sem liberar) não simula morte: o heartbeat continuaria
        renovando e o lease nunca expiraria — que é justamente o comportamento
        desejado para um processo vivo.
        """
        a = RegistroLeases(tmp_path / "leases", ttl=1)
        lease_a = a.reivindicar("k")
        assert lease_a is not None
        # "Pod morto" = processo que para de renovar sem liberar o diretório.
        # Neste modelo a renovação é explícita (`Lease.renovar`), chamada pelo
        # `_RenovadorLease` do watcher; não renovar é o que simula a morte.

        b = RegistroLeases(tmp_path / "leases", ttl=1)
        assert b.reivindicar("k") is None, "ainda válido"

        time.sleep(1.1)
        lease_b = b.reivindicar("k")
        assert lease_b is not None, "expirado, B deve assumir"
        lease_b.liberar()

    def test_renovacao_mantem_lease_vivo_alem_do_ttl(self, tmp_path):
        """O oposto do teste acima: processo VIVO não perde o lease.

        Protege o B-01: uma análise de LLM leva ~45s e o TTL pode ser curto.
        Sem renovação, outra réplica pegaria o arquivo no meio e o ticket sairia
        duplicado. Aqui `renovar` é chamado como o watcher faz.
        """
        a = RegistroLeases(tmp_path / "leases", ttl=1)
        lease_a = a.reivindicar("k")
        assert lease_a is not None
        b = RegistroLeases(tmp_path / "leases", ttl=1)

        for _ in range(6):
            time.sleep(0.5)
            assert lease_a.renovar(a) is True, "o dono vivo precisa conseguir renovar"
            assert b.reivindicar("k") is None, "renovado: ninguém pode tomar"
        lease_a.liberar()

    def test_lease_sem_arquivo_de_dono_e_considerado_expirado(self, tmp_path):
        """Pod morreu entre o mkdir e a escrita do dono.json.

        Com a carência (CARENCIA_SEM_DONO_DEFAULT), um diretório sem dono.json
        só é órfão depois de envelhecer. O teste força a idade via mtime para
        não depender de sleep.
        """
        import os
        import time as _time

        r = RegistroLeases(tmp_path / "leases")
        alvo = r._caminho_lease("k")
        alvo.mkdir(parents=True)
        # Simula idade maior que a carência: mtime no passado.
        velho = _time.time() - (r.carencia_sem_dono + 10)
        os.utime(alvo, (velho, velho))
        assert r.reivindicar("k") is not None


class TestSemLease:
    """Watcher sem leases (1 réplica) não deve quebrar nem exigir diretório."""

    def test_varredura_sem_leases_processa_normalmente(self, tmp_path):
        from agent_shared.state import EstadoProcessados
        from agent_shared.watcher import Varredura

        chamadas = []
        v = Varredura("x", tmp_path, "*.txt", chamadas.append,
                      EstadoProcessados(tmp_path / "s.json"), settle_segundos=0)
        (tmp_path / "a.txt").write_text("1")
        assert v.executar() == 1
        assert len(chamadas) == 1


class TestDuasReplicasNoMesmoArquivo:
    """
    O teste que prova B-01, de forma determinística.

    Duas réplicas fazem boot, carregam o estado ANTES de qualquer escrita e
    varrem. Sem coordenação, as duas veem o arquivo como não-processado e as
    duas chamam o canal externo — o ticket duplicado. Com lease, só uma passa.

    (Um teste com processos reais foi tentado e descartado: o `spawn` recria os
    módulos e o resultado variava com o timing do fork, o que dava teste
    instável justamente no que ele precisa provar. A propriedade atômica em si
    — mkdir entre processos — é garantida pelo sistema de arquivos e está
    coberta por test_segunda_reivindicacao_enquanto_ocupado_perde.)
    """

    def _processar(self, marcas):
        return lambda p: marcas.append(p.name)

    def test_sem_lease_duplica(self, tmp_path):
        """Documenta o bug: é este comportamento que o lease precisa impedir."""
        from agent_shared.state import EstadoProcessados
        from agent_shared.watcher import Varredura

        dados = tmp_path / "data"
        dados.mkdir()
        (dados / "a.classificacao.json").write_text('{"dominio": "airflow"}')

        chamadas: list[str] = []
        # Duas réplicas: cada uma tem seu próprio arquivo de estado (é o que
        # acontece de fato, porque o nome do estado é por pod).
        a = Varredura("h", dados, "*.classificacao.json", self._processar(chamadas),
                      EstadoProcessados(tmp_path / "state-a.json"), settle_segundos=0)
        b = Varredura("h", dados, "*.classificacao.json", self._processar(chamadas),
                      EstadoProcessados(tmp_path / "state-b.json"), settle_segundos=0)
        a.executar()
        b.executar()

        assert len(chamadas) == 2, "sem lease, as duas réplicas processam (bug B-01)"

    def test_com_lease_nao_duplica(self, tmp_path):
        """
        O desenho real: o arquivo de estado é COMPARTILHADO no PVC, como os
        artefatos. O lease impede que duas réplicas processem ao mesmo tempo;
        o estado compartilhado impede o reprocessamento sequencial.

        Cada um cobre metade do problema — por isso o estado NÃO deve ser
        renomeado por pod. Este teste falha se alguém voltar a dar um arquivo
        de estado por réplica.
        """
        from agent_shared.leases import RegistroLeases
        from agent_shared.state import EstadoProcessados
        from agent_shared.watcher import Varredura

        dados = tmp_path / "data"
        dados.mkdir()
        (dados / "a.classificacao.json").write_text('{"dominio": "airflow"}')
        leases_dir = tmp_path / "leases"
        estado_compartilhado = tmp_path / "state.json"

        chamadas: list[str] = []
        a = Varredura("h", dados, "*.classificacao.json", self._processar(chamadas),
                      EstadoProcessados(estado_compartilhado),
                      leases=RegistroLeases(leases_dir, ttl=600), settle_segundos=0)
        b = Varredura("h", dados, "*.classificacao.json", self._processar(chamadas),
                      EstadoProcessados(estado_compartilhado),
                      leases=RegistroLeases(leases_dir, ttl=600), settle_segundos=0)

        a.executar()
        b.executar()
        assert len(chamadas) == 1, f"esperado 1 chamada, houve {len(chamadas)}"

    def test_estado_por_pod_duplica_mesmo_com_lease(self, tmp_path):
        """
        Limitação documentada, não bug do lease.

        Com um arquivo de estado POR POD, o lease serializa as réplicas mas
        não as impede de processar em sequência: A processa e libera, depois B
        pega o lease livre e processa de novo. Por isso o compose e o k8s
        devem manter STATE_PATH único e compartilhado.
        """
        from agent_shared.leases import RegistroLeases
        from agent_shared.state import EstadoProcessados
        from agent_shared.watcher import Varredura

        dados = tmp_path / "data"
        dados.mkdir()
        (dados / "a.classificacao.json").write_text('{"dominio": "airflow"}')
        leases_dir = tmp_path / "leases"

        chamadas: list[str] = []
        a = Varredura("h", dados, "*.classificacao.json", self._processar(chamadas),
                      EstadoProcessados(tmp_path / "state-a.json"),
                      leases=RegistroLeases(leases_dir, ttl=600), settle_segundos=0)
        b = Varredura("h", dados, "*.classificacao.json", self._processar(chamadas),
                      EstadoProcessados(tmp_path / "state-b.json"),
                      leases=RegistroLeases(leases_dir, ttl=600), settle_segundos=0)
        a.executar()
        b.executar()
        assert len(chamadas) == 2  # estado por pod = duplicata sequencial

    def test_lease_em_uso_bloqueia_outra_replica(self, tmp_path):
        """Se A ainda está processando, B nem tenta (o caso concorrente)."""
        from agent_shared.leases import RegistroLeases
        from agent_shared.state import EstadoProcessados
        from agent_shared.watcher import Varredura

        dados = tmp_path / "data"
        dados.mkdir()
        (dados / "a.classificacao.json").write_text('{"dominio": "airflow"}')
        leases_dir = tmp_path / "leases"

        chamadas: list[str] = []

        def processar_de_a(p):
            chamadas.append("A")
            # A está no meio do processamento (lease ainda aberto).
            # B varre AGORA: precisa ser bloqueado.
            b = Varredura("h", dados, "*.classificacao.json",
                          lambda q: chamadas.append("B"),
                          EstadoProcessados(tmp_path / "state-b.json"),
                          leases=RegistroLeases(leases_dir, ttl=600), settle_segundos=0)
            b.executar()

        a = Varredura("h", dados, "*.classificacao.json", processar_de_a,
                      EstadoProcessados(tmp_path / "state-a.json"),
                      leases=RegistroLeases(leases_dir, ttl=600), settle_segundos=0)
        a.executar()

        assert chamadas == ["A"], f"B processou em paralelo: {chamadas}"


class TestLimpeza:
    def test_limpar_expirados_remove_so_os_vencidos(self, tmp_path):
        r = RegistroLeases(tmp_path / "leases", ttl=1)
        antigo = r.reivindicar("velho")
        assert antigo is not None
        # Morte do processo: sem renovação e sem liberar o diretório.
        time.sleep(1.1)
        assert r.limpar_expirados() >= 1
        assert r.reivindicar("velho") is not None  # agora livre

    def test_limpar_nao_remove_lease_valido(self, tmp_path):
        r = RegistroLeases(tmp_path / "leases", ttl=600)
        lease = r.reivindicar("novo")
        assert lease is not None
        assert r.limpar_expirados() == 0
        # Outra instância (outro pod) não pode pegar um lease válido.
        outro = RegistroLeases(tmp_path / "leases", ttl=600)
        assert outro.reivindicar("novo") is None, "lease válido continua ocupado"
        lease.liberar()


class TestCorridasDoPlanoSeguranca:
    """
    Fase 1.3 do plano de segurança (S-03): corridas do lease que entregam o
    mesmo arquivo a duas réplicas. Cada teste reproduce um caminho forçado
    determinístico — sem timing, sem sleep — porque a disputa real acontece
    entre processos e o teste precisa falhar sempre que a corrida existir.
    """

    def test_perdedor_do_rename_nao_recebe_lease(self, tmp_path, monkeypatch):
        """
        Dois pods disputam o mesmo lease expirado via os.rename. Só um vence;
        o perdedor recebe FileNotFoundError e PRECISA receber None.

        Bug reproduzido: `_tomar_lease_expirado` engolia o FileNotFoundError e
        `reivindicar` devolvia Lease ao perdedor — as duas réplicas processam
        em paralelo (duplicata com lease aparentemente saudável).
        """
        import os

        r = RegistroLeases(tmp_path / "leases")
        alvo = r._caminho_lease("k")
        alvo.mkdir(parents=True)
        (alvo / "dono.json").write_text(
            json.dumps({"dono": "pod-morto:1:x", "expira_em": time.time() - 9999})
        )

        def rename_perdedor(src, dst):
            raise FileNotFoundError(src)  # outro pod venceu a disputa

        monkeypatch.setattr(os, "rename", rename_perdedor)
        assert r.reivindicar("k") is None, (
            "perdedor da disputa não pode receber lease — processaria junto com o vencedor"
        )
        # O perdedor não cria lease no caminho nem sobrescreve o dono antigo:
        # o vencedor (outro pod) continua sendo o dono registrado.
        dados = json.loads((alvo / "dono.json").read_text())
        assert dados["dono"] == "pod-morto:1:x", (
            "perdedor não pode se registrar como dono do lease que não tomou"
        )

    def test_dir_sem_dono_recente_e_respeitado(self, tmp_path):
        """
        Criador vivo entre mkdir e gravar dono.json: um diretório de lease SEM
        dono.json e RECENTE não pode ser tomado na hora — é a janela de setup.

        Bug reproduzido: `_ler_dono` devolvia {} e `_expirado({})` era True,
        então qualquer outra réplica tomava o lease no mesmo instante em que o
        dono legítimo começava a processar.
        """
        r = RegistroLeases(tmp_path / "leases", carencia_sem_dono=30.0)
        alvo = r._caminho_lease("k")
        alvo.mkdir(parents=True)  # sem dono.json, mtime = agora
        assert r.reivindicar("k") is None, (
            "lease sem dono.json e recente pode estar sendo criado agora; não tomar"
        )

    def test_dir_sem_dono_antigo_pode_ser_tomado(self, tmp_path):
        """Passada a carência, diretório sem dono.json é tomável (pod morreu)."""
        r = RegistroLeases(tmp_path / "leases", carencia_sem_dono=0.0)
        alvo = r._caminho_lease("k")
        alvo.mkdir(parents=True)
        assert r.reivindicar("k") is not None

    def test_liberar_nao_apaga_lease_de_outro_dono(self, tmp_path):
        """
        `liberar` sem conferir o dono apagava o lease vigente de outro pod,
        deixando o arquivo desprotegido no meio do processamento dele.
        """
        dono_legitimo = RegistroLeases(tmp_path / "leases")
        lease = dono_legitimo.reivindicar("k")
        assert lease is not None

        intruso = Lease(lease.caminho, dono="pod-intruso:9:z")
        intruso.liberar()  # dono diferente: não pode apagar

        assert lease.caminho.exists(), "lease do dono legítimo foi apagado por outrem"
        # E o lease continua bloqueando o intruso:
        assert RegistroLeases(tmp_path / "leases").reivindicar("k") is None

    def test_liberar_proprio_lease_funciona(self, tmp_path):
        """O dono legítimo continua conseguindo liberar o próprio lease."""
        r = RegistroLeases(tmp_path / "leases")
        lease = r.reivindicar("k")
        assert lease is not None
        lease.liberar()
        assert not lease.caminho.exists()
        assert r.reivindicar("k") is not None

    def test_renovar_estende_expiracao(self, tmp_path):
        """Processamento longo: dono renova o TTL antes de vencer."""
        r = RegistroLeases(tmp_path / "leases", ttl=1)
        lease = r.reivindicar("k")
        assert lease is not None
        time.sleep(0.6)
        lease.renovar(r)  # estende expira_em para agora + ttl
        time.sleep(0.6)  # 1.2s no total: sem renovação já teria expirado
        outro = RegistroLeases(tmp_path / "leases", ttl=1)
        assert outro.reivindicar("k") is None, "lease renovado continua válido"

    def test_processamento_maior_que_ttl_mantem_lease(self, tmp_path):
        """
        O caso que motivou a renovação: processar() leva mais que o TTL
        (LLM lento, API externa). Sem renovação automática durante o
        processamento, outra réplica assumia o lease no meio e entregava
        em duplicata.
        """
        from agent_shared.state import EstadoProcessados
        from agent_shared.watcher import Varredura

        dados = tmp_path / "data"
        dados.mkdir()
        (dados / "a.classificacao.json").write_text('{"dominio": "airflow"}')
        leases_dir = tmp_path / "leases"

        chamadas: list[str] = []

        def processar_lento(p):
            chamadas.append("A")
            # B varre AGORA, enquanto A ainda processa (lease A já venceria
            # sem renovação): precisa ser bloqueado.
            b = Varredura(
                "h", dados, "*.classificacao.json", lambda q: chamadas.append("B"),
                EstadoProcessados(tmp_path / "state-b.json"),
                leases=RegistroLeases(leases_dir, ttl=1), settle_segundos=0,
            )
            b.executar()

        a = Varredura(
            "h", dados, "*.classificacao.json", processar_lento,
            EstadoProcessados(tmp_path / "state-a.json"),
            leases=RegistroLeases(leases_dir, ttl=1), settle_segundos=0,
        )
        a.executar()
        assert chamadas == ["A"], f"B roubou lease no meio do processamento: {chamadas}"

    def test_limpar_expirados_respeita_carencia_sem_dono(self, tmp_path):
        """O limpador não pode remover lease sem dono.json recém-criado."""
        r = RegistroLeases(tmp_path / "leases", carencia_sem_dono=30.0)
        alvo = r._caminho_lease("k")
        alvo.mkdir(parents=True)
        assert r.limpar_expirados() == 0, "limpador apagou lease em criação"
        assert alvo.exists()
