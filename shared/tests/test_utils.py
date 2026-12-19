"""
Testes para shared/utils.py
"""

import pytest

from agent_shared.schemas import BrutoInput, PipelineRecord
from agent_shared.utils import (
    PADROES_SENSIVEIS_DEFAULT,
    carregar_json,
    carregar_padroes_customizados,
    compilar_padroes,
    gerar_pipeline_id,
    redatar_texto,
    salvar_json,
    setup_logging,
)


class TestUtils:
    """Testes das utilitárias compartilhadas."""

    def test_setup_logging(self):
        """Testa configuração de logging."""
        logger = setup_logging("DEBUG", "test-agent")
        assert logger.level == 10  # DEBUG
        assert logger.name == "test-agent"

    def test_gerar_pipeline_id(self):
        """Testa geração de ID único."""
        conteudo = "test content"
        id1 = gerar_pipeline_id(conteudo)
        id2 = gerar_pipeline_id(conteudo)

        assert id1.startswith("pipe-")
        # IDs devem ser diferentes (counter garante unicidade)
        assert id1 != id2
        # Mas hash do conteúdo deve ser mesmo (penúltimo elemento)
        assert id1.split("-")[-2] == id2.split("-")[-2]

    def test_gerar_pipeline_id_diferente_conteudo(self):
        """Testa que conteúdo diferente gera hash diferente."""
        id1 = gerar_pipeline_id("conteudo 1")
        id2 = gerar_pipeline_id("conteudo 2")
        assert id1.split("-")[-2] != id2.split("-")[-2]

    def test_salvar_carregar_json(self, tmp_path):
        """Testa salvamento e carregamento de JSON."""
        arquivo = tmp_path / "test.json"
        dados = {"chave": "valor", "numero": 42, "lista": [1, 2, 3]}

        salvar_json(arquivo, dados)
        carregados = carregar_json(arquivo)

        assert carregados == dados

    def test_salvar_carregar_pydantic(self, tmp_path):
        """Testa salvamento e carregamento de modelo Pydantic."""
        arquivo = tmp_path / "record.json"

        bruto = BrutoInput(conteudo="teste", fonte="arquivo.txt")
        record = PipelineRecord(pipeline_id="pipe-123", bruto=bruto)

        salvar_json(arquivo, record)
        carregado = carregar_json(arquivo, PipelineRecord)

        assert isinstance(carregado, PipelineRecord)
        assert carregado.pipeline_id == "pipe-123"
        assert carregado.bruto.conteudo == "teste"

    def test_compilar_padroes_default(self):
        """Testa compilação dos padrões default."""
        padroes = compilar_padroes()
        assert len(padroes) == len(PADROES_SENSIVEIS_DEFAULT)
        for pattern, label in padroes:
            assert hasattr(pattern, "search")
            assert isinstance(label, str)

    def test_compilar_padroes_customizados(self):
        """Testa compilação com padrões customizados.

        Customizados agora entram PRIMEIRO (têm prioridade sobre os defaults,
        que poderiam casar antes e roubar o match — ex.: padrão composto S-01).
        """
        custom = [r"minha_chave=[^\s]+"]
        padroes = compilar_padroes(custom)
        assert len(padroes) == len(PADROES_SENSIVEIS_DEFAULT) + 1
        # Primeiro deve ser o custom (prioridade), defaults vêm depois.
        assert padroes[0][1] == "custom"
        assert padroes[1][1] != "custom"

    def test_redatar_texto_senha(self):
        """Testa redação de senha."""
        texto = "usuario=admin senha=minhasenha123 host=localhost"
        resultado, redacoes = redatar_texto(texto)

        assert "minhasenha123" not in resultado
        assert "[REDACTED:SENHA]" in resultado
        assert "senha" in redacoes

    def test_redatar_texto_token(self):
        """Testa redação de token."""
        texto = "Authorization: Bearer token=abc123xyz"
        resultado, redacoes = redatar_texto(texto)

        assert "abc123xyz" not in resultado
        assert "[REDACTED:TOKEN]" in resultado
        assert "token" in redacoes

    def test_redatar_texto_jwt(self):
        """Testa redação de JWT."""
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        texto = f"token={jwt}"
        resultado, redacoes = redatar_texto(texto)

        assert jwt not in resultado
        assert "[REDACTED:JWT]" in resultado
        assert "jwt" in redacoes

    def test_redatar_texto_keytab(self):
        """Testa redação de keytab."""
        texto = "keytab=/etc/krb5.keytab principal=user@REALM"
        resultado, redacoes = redatar_texto(texto)

        assert "/etc/krb5.keytab" not in resultado
        assert "[REDACTED:KEYTAB]" in resultado
        assert "keytab" in redacoes

    def test_redatar_texto_aws_keys(self):
        """Testa redação de chaves AWS."""
        texto = "AKIAIOSFODNN7EXAMPLE aws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        resultado, redacoes = redatar_texto(texto)

        assert "AKIAIOSFODNN7EXAMPLE" not in resultado
        assert "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY" not in resultado
        assert any("AWS" in r.upper() for r in redacoes)

    def test_redatar_texto_db_url(self):
        """Testa redação de URL de banco."""
        texto = "DATABASE_URL=postgres://user:senha123@localhost:5432/db"
        resultado, redacoes = redatar_texto(texto)

        assert "senha123" not in resultado
        assert "[REDACTED:DB_URL]" in resultado
        assert "db_url" in redacoes

    def test_redatar_case_insensitive(self):
        """Testa que redação é case-insensitive."""
        texto = "SENHA=secret123 Password=secret456 PaSsWoRd=secret789"
        resultado, redacoes = redatar_texto(texto)

        assert "secret123" not in resultado
        assert "secret456" not in resultado
        assert "secret789" not in resultado
        assert redacoes.count("senha") == 3

    def test_redatar_texto_limpo(self):
        """Testa que texto sem secrets não é alterado."""
        texto = "Erro: Connection timeout after 30s host=prod-db-01"
        resultado, redacoes = redatar_texto(texto)

        assert resultado == texto
        assert redacoes == []

    def test_redatar_multiplas_ocorrencias(self):
        """Testa múltiplas ocorrências do mesmo padrão."""
        texto = "senha=123 senha=456 token=abc token=def"
        resultado, redacoes = redatar_texto(texto)

        assert resultado.count("[REDACTED:SENHA]") == 2
        assert resultado.count("[REDACTED:TOKEN]") == 2
        assert redacoes.count("senha") == 2
        assert redacoes.count("token") == 2

    def test_logging_json_escapa_aspas_e_quebras_de_linha(self):
        """Evita log injection e JSON inválido quando a mensagem contém aspas ou \\n."""
        import json
        import logging

        logger = setup_logging("INFO", "test-json-safety")
        formatter = logger.handlers[0].formatter
        assert formatter is not None

        record = logging.LogRecord(
            name="test-json-safety",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg='erro com "aspas"\n{"level": "INFO", "fake": true}',
            args=(),
            exc_info=None,
        )
        linha = formatter.format(record)
        assert "\n" not in linha
        dados = json.loads(linha)
        assert dados["level"] == "ERROR"
        assert dados["agent"] == "test-json-safety"
        assert 'erro com "aspas"' in dados["message"]

    def test_redatar_bearer_opaco_e_basic_auth(self):
        """Headers Authorization Bearer (não-JWT) e Basic precisam ser redatados."""
        texto = (
            "Authorization: Bearer opaque_token_xyz987654\n"
            "Authorization: Basic dXNlcjpzZW5oYTEyMw=="
        )
        resultado, redacoes = redatar_texto(texto)

        assert "opaque_token_xyz987654" not in resultado
        assert "dXNlcjpzZW5oYTEyMw==" not in resultado
        assert redacoes.count("token") == 2

    def test_redatar_pem_privada_multilinha(self):
        """Blocos PEM multi-linha devem ser redatados por inteiro."""
        texto = (
            "antes\n"
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEAfakekeymaterial1234567890\n"
            "secondlineoffakekeymaterial\n"
            "-----END RSA PRIVATE KEY-----\n"
            "depois"
        )
        resultado, redacoes = redatar_texto(texto)

        assert "MIIEowIBAAKCAQEA" not in resultado
        assert "secondlineoffakekeymaterial" not in resultado
        assert "[REDACTED:PRIVATE_KEY]" in resultado
        assert "private_key" in redacoes

    def test_redatar_jdbc_e_xml_configs(self):
        """URLs JDBC e propriedades XML de senha devem ser redatadas."""
        texto = (
            "url=jdbc:postgresql://svc_user:DbPass99@db.example:5432/analytics\n"
            "hive=jdbc:hive2://hive.example:10000/default;user=u;password=HivePass88;ssl=true\n"
            "<property><name>javax.jdo.option.ConnectionPassword</name>"
            "<value>MetaPass77</value></property>"
        )
        resultado, _ = redatar_texto(texto)

        assert "DbPass99" not in resultado
        assert "HivePass88" not in resultado
        assert "MetaPass77" not in resultado
        assert ";ssl=true" in resultado

    def test_redatar_senha_com_espacos_entre_aspas_e_sem_falso_positivo(self):
        """Valores entre aspas com espaços são redatados; 'bypass=true' não é senha."""
        texto = '{"password": "minha senha secreta"} bypass=true'
        resultado, _ = redatar_texto(texto)

        assert "minha senha secreta" not in resultado
        assert "bypass=true" in resultado

    def test_redatar_tokens_plataforma_e_webhooks(self):
        """Tokens de plataformas conhecidas e webhooks com segredo na URL."""
        texto = (
            "gh=ghp_1234567890abcdefghij123456\n"
            "gl=glpat-1234567890abcdefghij\n"
            "ai=sk-ant-api03-1234567890abcdefghij\n"
            "slack=https://hooks.slack.com/services/T000/B000/SECRETTOKEN\n"
            "gchat=https://chat.googleapis.com/v1/spaces/AAA/messages?key=K1&token=T1"
        )
        resultado, _ = redatar_texto(texto)

        assert "ghp_1234567890" not in resultado
        assert "glpat-1234567890" not in resultado
        assert "sk-ant-api03" not in resultado
        assert "SECRETTOKEN" not in resultado
        assert "key=K1" not in resultado

    def test_carregar_padroes_customizados(self, tmp_path):
        """Carrega regex extras de arquivo (ignorando comentários) e inline."""
        arq = tmp_path / "padroes.txt"
        arq.write_text("# comentário\n\nHOST-[0-9]{4}\n", encoding="utf-8")

        padroes = carregar_padroes_customizados(
            caminho=arq,
            inline="CORP-[A-Z]+;;INTERNAL_[0-9]+",
        )
        assert padroes == ["HOST-[0-9]{4}", "CORP-[A-Z]+", "INTERNAL_[0-9]+"]

        compilados = compilar_padroes(padroes)
        resultado, redacoes = redatar_texto("erro em HOST-1234 na rede CORP-PROD", compilados)
        assert "HOST-1234" not in resultado
        assert "CORP-PROD" not in resultado
        assert redacoes.count("custom") == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])