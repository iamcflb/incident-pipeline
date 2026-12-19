"""
Testes do ciclo de vida do arquivo bruto (S-02, fase 1.2 do plano de segurança).

O bruto é o artefato mais sensível do PVC: contém os segredos que a redação
removeu. O plano exige que ele não sobreviva à publicação do `_limpo.txt` e
que falhas o mandem para quarentena em vez de deixá-lo em `/data/in`.
"""
import os
import time
from pathlib import Path

from agent_shared.retention import limpar_arquivos_antigos


class TestApagarBrutoAposPublicacao:
    """Fase 1.2.1: após o e2e, não resta `bruto_*.txt` em /data/in."""

    def test_bruto_e_apagado_apos_concluir(self, tmp_path):
        from agent_shared.state import EstadoProcessados
        from agent_shared.watcher import Varredura

        dados = tmp_path / "data"
        dados.mkdir()
        bruto = dados / "bruto_teste.txt"
        bruto.write_text("ERROR senha=abc123")

        chamadas: list[str] = []

        def processar(p):
            chamadas.append(p.name)
            (tmp_path / "out").mkdir(exist_ok=True)
            (tmp_path / "out" / f"{p.stem}_limpo.txt").write_text("limpo")

        v = Varredura(
            "redator", dados, "bruto*.txt", processar,
            EstadoProcessados(tmp_path / "s.json"), settle_segundos=0,
            ao_concluir=lambda p: p.unlink(missing_ok=True),
        )
        v.executar()

        assert chamadas == ["bruto_teste.txt"]
        assert not bruto.exists(), "bruto com segredo sobreviveu à publicação (S-02)"

    def test_limpo_publicado_antes_do_bruto_ser_apagado(self, tmp_path):
        """O limpo precisa existir ANTES de apagar a única outra cópia."""
        from agent_shared.state import EstadoProcessados
        from agent_shared.watcher import Varredura

        dados = tmp_path / "data"
        dados.mkdir()
        bruto = dados / "bruto_x.txt"
        bruto.write_text("conteudo")
        ordem: list[str] = []

        def processar(p):
            ordem.append("processar")

        def ao_concluir(p):
            assert (tmp_path / "out").exists(), "apagou bruto sem limpo publicado"
            ordem.append("apagar")

        (tmp_path / "out").mkdir()
        v = Varredura(
            "redator", dados, "bruto*.txt", processar,
            EstadoProcessados(tmp_path / "s.json"), settle_segundos=0,
            ao_concluir=ao_concluir,
        )
        v.executar()
        assert ordem == ["processar", "apagar"]

    def test_falha_no_ao_concluir_nao_derruba_varredura_nem_reprocessa(self, tmp_path):
        """Falha ao apagar (ex.: permissão) não reintroduz o arquivo na fila."""
        from agent_shared.state import EstadoProcessados
        from agent_shared.watcher import Varredura

        dados = tmp_path / "data"
        dados.mkdir()
        (dados / "bruto_y.txt").write_text("conteudo")

        chamadas: list[str] = []

        def rebentar(p):
            raise OSError("EBADF (simulado)")

        v = Varredura(
            "redator", dados, "bruto*.txt", chamadas.append,
            EstadoProcessados(tmp_path / "s.json"), settle_segundos=0,
            ao_concluir=rebentar,
        )
        n1 = v.executar()
        assert n1 == 1
        # Segunda varredura: estado já tem a chave; nada reprocessa.
        n2 = v.executar()
        assert [p.name for p in chamadas] == ["bruto_y.txt"]
        assert n2 == 0


class TestQuarentena:
    """Fase 1.2.2: bruto com falha sai de /data/in para quarentena restrita."""

    def _registrar_quarentena(self, quarentena_fn, state_dir, bruto):
        """Registra a função de quarentena no STATE_DIR dado (injeção p/ teste)."""
        return quarentena_fn(bruto)

    def _carregar_watcher_redator(self):
        """Carrega `agents/redator/watcher.py` por caminho (não é pacote importável:
        ele faz sys.path.insert para o caminho da imagem)."""
        import importlib.util

        raiz = Path(__file__).resolve().parents[2]
        caminho = raiz / "agents" / "redator" / "watcher.py"
        spec = importlib.util.spec_from_file_location("redator_watcher_s02", caminho)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_bruto_com_falha_vai_para_quarentena(self, tmp_path, monkeypatch):
        rw = self._carregar_watcher_redator()

        in_dir = tmp_path / "in"
        state_dir = tmp_path / ".state"
        in_dir.mkdir(); state_dir.mkdir()
        bruto = in_dir / "bruto_erro.txt"
        bruto.write_text("conteudo com senha=xyz")

        monkeypatch.setattr(rw, "STATE_DIR", state_dir)
        destino = rw.quarentena(bruto)

        assert destino.parent == state_dir / "quarentena"
        assert not bruto.exists(), "bruto com falha continuou no dir público (S-02)"
        assert destino.exists()

    def test_quarentena_expira_por_retention(self, tmp_path, monkeypatch):
        rw = self._carregar_watcher_redator()

        state_dir = tmp_path / ".state"
        state_dir.mkdir(parents=True)
        monkeypatch.setattr(rw, "STATE_DIR", state_dir)

        qdir = state_dir / "quarentena"
        qdir.mkdir()
        velho = qdir / "bruto_velho.txt"
        velho.write_text("antigo")
        passado = time.time() - (31 * 86400)
        os.utime(velho, (passado, passado))

        removidos = rw.limpar_quarentena(30.0)
        assert removidos == 1
        assert not velho.exists()

    def test_quarentena_zero_dias_mantem(self, tmp_path, monkeypatch):
        rw = self._carregar_watcher_redator()

        state_dir = tmp_path / ".state"
        state_dir.mkdir(parents=True)
        monkeypatch.setattr(rw, "STATE_DIR", state_dir)
        qdir = state_dir / "quarentena"
        qdir.mkdir()
        (qdir / "b.txt").write_text("x")
        assert rw.limpar_quarentena(0) == 0


class TestIntegracaoBrutoNoWatcher:
    """O watcher do redator precisa ligar `ao_concluir` de verdade."""

    def test_watcher_redator_passa_ao_concluir(self):

        raiz = Path(__file__).resolve().parents[2]
        fonte = (raiz / "agents" / "redator" / "watcher.py").read_text()
        assert "ao_concluir=apagar_bruto_se_publicado" in fonte, (
            "watcher do redator não liga a apagagem do bruto (S-02)"
        )

    def test_limpar_arquivos_antigos_ignora_ocultos(self, tmp_path):
        """Tmp files de escrita atômica (ocultos) não são podados no meio."""
        oculto = tmp_path / ".bruto_x.txt.tmp"
        oculto.write_text("escrevendo")
        passado = time.time() - (31 * 86400)
        os.utime(oculto, (passado, passado))

        assert limpar_arquivos_antigos(tmp_path, 30.0) == 0
        assert oculto.exists()
