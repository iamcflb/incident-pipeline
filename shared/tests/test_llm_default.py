"""
Testes do invariante "LLM desligado por padrão" (fase 0 / LLM do plano).

O plano exige `USAR_LLM=false` por default. Os manifests (k8s, compose)
forçam false, mas o DEFAULT DA BIBLIOTECA também precisa ser false: qualquer
uso fora do k8s (run-pipeline, outro consumer do pacote) não pode ligar o LLM
implicitamente — a análise iria ao provedor externo sem aprovação formal.
"""
from agent_shared.schemas import EspecialistaConfig


class TestLLMDesligadoPorPadrao:
    def test_default_da_biblioteca_e_false(self):
        cfg = EspecialistaConfig(input_path="/tmp/x", output_path="/tmp/y")
        assert cfg.usar_llm is False, (
            "EspecialistaConfig.usar_llm default True liga LLM fora do k8s "
            "(fase 0 do plano: LLM só com aprovação explícita)"
        )

    def test_ligado_so_com_escolha_explicita(self):
        cfg = EspecialistaConfig(input_path="/tmp/x", output_path="/tmp/y", usar_llm=True)
        assert cfg.usar_llm is True

    def test_contagem_de_usos_true_no_repo(self):
        """Nenhum código de produção pode ligar por padrão.

        `usar_llm=True` explícito só é aceitável em teste (escolha declarada)
        ou lendo env/secrets — nunca como default de config.
        """
        import re
        from pathlib import Path

        raiz = Path(__file__).resolve().parents[2]
        proibidos: list[str] = []
        for padrao in ["agents/*/src/**/*.py", "shared/src/**/*.py"]:
            for arquivo in raiz.glob(padrao):
                texto = arquivo.read_text()
                for linha in texto.splitlines():
                    if re.search(r"usar_llm\s*[:=]\s*True", linha) and "False" not in linha:
                        proibidos.append(f"{arquivo.name}: {linha.strip()}")
        assert not proibidos, f"usar_llm=True como default em: {proibidos}"
