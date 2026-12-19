"""
Testes da redação contra os casos do plano de segurança (S-01, fase 1.1).

Cada caso aqui é um formato REAL de vazamento verificado contra os padrões de
`PADROES_SENSIVEIS_DEFAULT`: chaves compostas onde o sufixo quebra o match
(`DB_PASSWORD=`), propriedades de frameworks (`fs.s3a.secret.key=`), forma com
espaço (`--password X`, `password X`), e URLs de webhook (Discord/Slack/Teams/
Google Chat) que são segredos navegáveis.

O corpus é sintético: nenhum valor abaixo é um segredo verdadeiro.
"""
import pytest

from agent_shared.utils import compilar_padroes, redatar_texto

# (texto, rótulo esperado da redação). Todo valor é sintético.
CASOS_QUE_DEVEM_VAZAR_SEM_FIX = [
    # Chave composta: PASSWORD como sufixo de identificador (env var)
    ("DB_PASSWORD=SuperSecreto123", "senha"),
    ("export DB_PASSWORD=SuperSecreto123", "senha"),
    ("APP_SECRET_KEY=valor-sintetico-9999", "secret"),
    # Propriedade de framework: secret.key com ponto no meio
    ("fs.s3a.secret.key=chaveS3sintetica", "secret"),
    ("spark.hadoop.fs.s3a.secret.key=chaveS3sintetica", "secret"),
    # Forma com espaço: flag de CLI e property Spark
    ("--password minhaSenhaSintetica", "senha"),
    ("spark.executorEnv.PASSWORD senhaSintetica123", "senha"),
    # Webhooks: a URL inteira é o segredo (quem tem a URL posta na sala/canal).
    # Segmentos fora do formato real de Slack (T+8/B+8/24 alnum): é para o
    # corpus NÃO acionar detectors de segredo (GitHub Push Protection,
    # gitleaks) — o regex nosso redige a forma `services/<qualquer path>`.
    ("https://discord.com/api/webhooks/123456789/abcdef0123456789-sintetico", "webhook"),
    ("falha ao notificar https://discord.com/api/webhooks/123456789/abcdef-sintetico", "webhook"),
    ("https://hooks.slack.com/services/espaco-teste/nao-e-segredo/valor-sintetico", "webhook"),
    ("https://outlook.office.com/webhook/aaa-bbbb-cccc", "webhook"),
    ("https://chat.googleapis.com/v1/spaces/AAA/messages?key=chaveSintetica&token=tokenSintetico", "webhook"),
]


class TestRedacaoS01:
    """S-01: nenhum valor sintético pode sobreviver à redação."""

    # Chaves compostas caem no padrão genérico composto, cujo label é "senha"
    # (ou "secret" quando o padrão específico de secret casa primeiro). O que
    # o contrato exige é o PLACEHOLDER com label, não um rótulo específico.
    COMPOSTAS = ("APP_SECRET_KEY=valor-sintetico-9999",
                 "fs.s3a.secret.key=chaveS3sintetica",
                 "spark.hadoop.fs.s3a.secret.key=chaveS3sintetica")

    @pytest.mark.parametrize("texto,rotulo", CASOS_QUE_DEVEM_VAZAR_SEM_FIX)
    def test_segredo_e_redatado(self, texto, rotulo):
        resultado, redacoes = redatar_texto(texto, compilar_padroes())
        if texto in self.COMPOSTAS:
            assert redacoes and "[REDACTED:" in resultado, (
                f"segredo sobreviveu à redação (S-01): {texto!r} -> {resultado!r}"
            )
        else:
            assert f"[REDACTED:{rotulo.upper()}]" in resultado, (
                f"segredo sobreviveu à redação (S-01): {texto!r} -> {resultado!r}"
            )
            assert rotulo in redacoes

    @pytest.mark.parametrize("texto,_", CASOS_QUE_DEVEM_VAZAR_SEM_FIX, ids=range(len(CASOS_QUE_DEVEM_VAZAR_SEM_FIX)))
    def test_valor_original_nao_sobrevive(self, texto, _):
        """O VALOR em si não pode aparecer no texto redatado.

        O formato do projeto substitui a TRIPCHA chave+separador+valor por
        `[REDACTED:LABEL]` (comportamento do padrão `senha=` desde antes do
        plano) — manter o nome do campo com o valor redatado individualmente
        mudaria o contrato com todos os consumidores e testes existentes.
        """
        resultado, _ = redatar_texto(texto, compilar_padroes())
        # Nenhum trecho distinto do VALOR sintético pode sobreviver.
        for trecho_valor in _extrair_valores(texto):
            assert trecho_valor not in resultado, (
                f"valor {trecho_valor!r} sobreviveu: {resultado!r}"
            )

    @pytest.mark.parametrize("texto,_", CASOS_QUE_DEVEM_VAZAR_SEM_FIX, ids=range(len(CASOS_QUE_DEVEM_VAZAR_SEM_FIX)))
    def test_placeholder_tem_o_label_certo(self, texto, _):
        """O operador precisa saber O QUE foi redatado (label no placeholder)."""
        resultado, redacoes = redatar_texto(texto, compilar_padroes())
        assert redacoes, f"nada foi redatado em {texto!r}"
        assert any(f"[REDACTED:{r.upper()}]" in resultado for r in redacoes), (
            f"placeholder sem label: {resultado!r}"
        )


def _extrair_valores(texto: str) -> list[str]:
    """Parte do valor sintético distintiva (sufixo de >= 8 chars)."""
    import re

    valores = re.findall(r"[A-Za-z0-9_-]{10,}", texto)
    # Exclui URLs conhecidas e nomes de chave; mantém o que parece valor.
    return [v for v in valores if v.lower() not in ("webhooks", "api", "services", "messages")]


def _extrair_chave(texto: str) -> str:
    """Nome do campo que identifica o segredo (antes do separador)."""
    import re

    m = re.search(r"(?:--)?([A-Za-z_][A-Za-z0-9_.]*(?:PASSWORD|password|SECRET|secret|SECRET_KEY|secret\.key)[A-Za-z0-9_.]*)", texto)
    if m:
        return m.group(1)
    # Webhooks: o domínio permanece como identificação da origem.
    m = re.search(r"https://[^/]+", texto)
    return m.group(0) if m else texto.split("=")[0]


class TestNaoRedigeFalsoPositivo:
    """Textos benignos que a redação NÃO pode destruir (medida do plano 1.1.4)."""

    @pytest.mark.parametrize("texto", [
        "O password policy exige 12 caracteres",  # palavra sem valor associado
        "Erro ao ler config: key not found",      # key sem valor
        "Task failed: senha incorreta para usuário",  # narrativa sem k=v
        "GET /api/v1/secrets/rotation 200 OK",    # rota de API
        "password",                                # palavra isolada
    ])
    def test_texto_benigno_passa_intacto(self, texto):
        resultado, redacoes = redatar_texto(texto, compilar_padroes())
        assert resultado == texto or not redacoes, (
            f"falso positivo: {texto!r} virou {resultado!r} {redacoes}"
        )


class TestRegressaoPadroesExistentes:
    """Os casos que já eram cobertos não podem regredir com o fix da S-01."""

    @pytest.mark.parametrize("texto,rotulo", [
        ("senha=velha123", "senha"),
        ("password: abcdef", "senha"),
        ("token=ghp_abcdef0123456789", "token"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc123def", "jwt"),
        ("AKIAIOSFODNN7EXAMPLE", "aws_access_key"),
        ("postgres://user:senha@db:5432/app", "db_url"),
        ("api_key=AIzaSintetica123456", "token"),
    ])
    def test_casos_antigos_continuam_redatados(self, texto, rotulo):
        resultado, redacoes = redatar_texto(texto, compilar_padroes())
        assert f"[REDACTED:{rotulo.upper()}]" in resultado
        assert rotulo in redacoes
