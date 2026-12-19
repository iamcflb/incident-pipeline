"""
Testes da autenticação do ingest (S-04, fase 1.4 do plano de segurança).

O receiver aceita requisições sem token quando `INGEST_AUTH_TOKEN` está vazio.
O plano exige fail-closed em hml/prod: sem token configurado, o processo não
sobe (o pod não fica pronto) — e não aceita tudo por default.

Cada teste do plano tem aceite explícito:
  1.4.1 -> inicialização falha sem token fora de ambiente local
  1.4.2 -> requisição com token errado recebe 401 (comparação constante)
  1.4.3 -> limite de requisições (rate limit) e timeout de leitura
"""
import threading
import time

import pytest

from redator.ingest import (
    RATE_MAX_PADRAO_NAO_LOCAL,
    criar_ingest_server,
    resolver_rate_limit,
)


class _Resp:
    """Contexto mínimo de resposta do http.client para testes diretos."""

    def __init__(self, codigo, corpo=b""):
        self.codigo = codigo
        self.corpo = corpo

    def read(self):
        return self.corpo


def _post_raw(host, port, corpo: bytes, headers: dict | None = None) -> tuple[int, bytes]:
    """POST sem urllib (controle total de headers), devolve (status, corpo).

    `Connection: close` para o servidor não segurar a conexão entre chamadas.
    """
    import http.client

    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        cabec = {"Connection": "close", "Content-Length": str(len(corpo))}
        cabec.update(headers or {})
        conn.request("POST", "/ingest", body=corpo, headers=cabec)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


class TestFailClosed:
    """1.4.1: sem token configurado, o ingest não pode subir aceitando tudo."""

    def test_criar_sem_token_falha_fora_do_local(self, monkeypatch):
        monkeypatch.setenv("INGEST_ENV", "hml")
        with pytest.raises(RuntimeError, match="INGEST_AUTH_TOKEN"):
            criar_ingest_server(in_dir="/tmp/nao-usado", host="127.0.0.1", port=0, ambiente="hml")

    def test_criar_sem_token_falha_em_prod(self):
        with pytest.raises(RuntimeError, match="INGEST_AUTH_TOKEN"):
            criar_ingest_server(in_dir="/tmp/nao-usado", host="127.0.0.1", port=0, ambiente="prod")

    def test_criar_com_token_vazio_falha(self):
        with pytest.raises(RuntimeError, match="INGEST_AUTH_TOKEN"):
            criar_ingest_server(in_dir="/tmp/nao-usado", host="127.0.0.1", port=0, auth_token="", ambiente="prod")

    def test_ambiente_local_permite_sem_token(self, tmp_path):
        """Desenvolvimento local (`make run-*`, compose) continua sem token."""
        srv = criar_ingest_server(in_dir=tmp_path, host="127.0.0.1", port=0, ambiente="local")
        srv.server_close()


class TestAutenticacao:
    """1.4.2: aceite do plano — requisição sem token recebe 401."""

    @pytest.fixture
    def server(self, tmp_path):
        from redator.ingest import iniciar_ingest_server

        srv = iniciar_ingest_server(
            in_dir=tmp_path, host="127.0.0.1", port=0,
            auth_token="segredo-sintetico", ambiente="local", max_bytes=65536,
        )
        porta = srv.server_address[1]
        yield "127.0.0.1", porta, tmp_path
        srv.shutdown()
        srv.server_close()

    def test_token_errado_recebe_401(self, server):
        host, porta, _ = server
        status, _ = _post_raw(host, porta, b"x", {"Authorization": "Bearer errado"})
        assert status == 401

    def test_header_malformado_recebe_401(self, server):
        host, porta, _ = server
        status, _ = _post_raw(host, porta, b"x", {"Authorization": "Basic dXNlcjpwYXNz"})
        assert status == 401

    def test_token_certo_recebe_202(self, server):
        host, porta, tmp = server
        status, corpo = _post_raw(
            host, porta, b"ERROR teste",
            {"Authorization": "Bearer segredo-sintetico", "Content-Type": "text/plain"},
        )
        assert status == 202, corpo
        # e o arquivo entrou no in_dir
        assert list(tmp.glob("bruto_*.txt"))

    def test_token_com_prefixo_do_valor_nao_vaza_por_comparacao(self, server):
        """Token que é prefixo do certo NÃO autoriza (compare_digest no par cheio)."""
        host, porta, _ = server
        status, _ = _post_raw(host, porta, b"x", {"Authorization": "Bearer segredo"})
        assert status == 401


class TestRateLimit:
    """1.4.3a: limite de requisições por janela."""

    @pytest.fixture
    def server_rl(self, tmp_path):
        from redator.ingest import iniciar_ingest_server

        srv = iniciar_ingest_server(
            in_dir=tmp_path, host="127.0.0.1", port=0,
            auth_token="tok", ambiente="local", max_bytes=65536,
            rate_limit=(5, 1.0),  # 5 req por segundo
        )
        porta = srv.server_address[1]
        yield "127.0.0.1", porta
        srv.shutdown()
        srv.server_close()

    def test_excedente_recebe_429(self, server_rl):
        host, porta = server_rl
        codigos = []
        for _ in range(8):
            status, _ = _post_raw(host, porta, b"x", {"Authorization": "Bearer tok"})
            codigos.append(status)
        assert 429 in codigos, f"sem 429 com 8 req em rajada: {codigos}"
        assert codigos.count(202) == 5, f"limite não respeitado: {codigos}"

    def test_janela_se_renova(self, server_rl):
        host, porta = server_rl
        for _ in range(5):
            _post_raw(host, porta, b"x", {"Authorization": "Bearer tok"})
        time.sleep(1.1)
        status, _ = _post_raw(host, porta, b"x", {"Authorization": "Bearer tok"})
        assert status == 202, "janela não renovou"


class TestTimeoutLeitura:
    """1.4.3b: cliente lento não prende thread do servidor."""

    def test_corpo_incompleto_nao_prende_thread(self, tmp_path):
        """Cliente que anuncia Content-Length e não envia: a leitura estoura."""
        import socket
        import time

        from redator.ingest import iniciar_ingest_server

        srv = iniciar_ingest_server(
            in_dir=tmp_path, host="127.0.0.1", port=0,
            auth_token="tok", ambiente="local", max_bytes=65536,
            timeout_leitura=1.0,
        )
        porta = srv.server_address[1]
        try:
            sock = socket.create_connection(("127.0.0.1", porta), timeout=5)
            sock.sendall(
                b"POST /ingest HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer tok\r\n"
                b"Content-Length: 1000\r\n\r\nabc"  # anuncia 1000, manda 3
            )
            sock.settimeout(8)
            inicio = time.monotonic()
            dados = b""
            try:
                while True:
                    pedaco = sock.recv(4096)
                    if not pedaco:
                        break
                    dados += pedaco
                    if b"408" in dados or b"400" in dados:
                        break
            except socket.timeout:
                pass
            duracao = time.monotonic() - inicio
            sock.close()
            srv.shutdown()
            assert b"408" in dados, f"esperado 408, veio: {dados[:80]!r}"
            # O servidor respondeu em ~timeout_leitura, não segurou até o infinito.
            assert duracao < 6, f"resposta levou {duracao:.1f}s (thread presa?)"
        finally:
            srv.server_close()


class TestResolverRateLimit:
    """B-29: o fio entre o processo e a lógica do handler existia e estava
    solto — `main()` nunca passava `rate_limit`, o processo real rodava com
    `rate_max=0`. Estes testes travam o default e a resolução de env."""

    def test_local_sem_env_nao_tem_limite(self, monkeypatch):
        monkeypatch.delenv("INGEST_RATE_MAX", raising=False)
        monkeypatch.delenv("INGEST_RATE_WINDOW", raising=False)
        assert resolver_rate_limit("local") is None

    def test_fora_de_local_tem_default_ligado(self, monkeypatch):
        monkeypatch.delenv("INGEST_RATE_MAX", raising=False)
        monkeypatch.delenv("INGEST_RATE_WINDOW", raising=False)
        assert resolver_rate_limit("hml") == (RATE_MAX_PADRAO_NAO_LOCAL, 60.0)
        assert resolver_rate_limit("prod") == (RATE_MAX_PADRAO_NAO_LOCAL, 60.0)

    def test_env_explicita_vence_default(self, monkeypatch):
        monkeypatch.setenv("INGEST_RATE_MAX", "10")
        monkeypatch.setenv("INGEST_RATE_WINDOW", "5")
        assert resolver_rate_limit("hml") == (10, 5.0)
        # Também vence em local (escolha explícita do operador).
        assert resolver_rate_limit("local") == (10, 5.0)

    def test_zero_desliga_em_qualquer_ambiente(self, monkeypatch):
        """INGEST_RATE_MAX=0 é a escolha explícita de desligar (análogo a
        INGEST_ENV=local), não o acidente que era antes."""
        monkeypatch.setenv("INGEST_RATE_MAX", "0")
        assert resolver_rate_limit("prod") is None

    def test_max_sem_janela_usa_default_de_janela(self, monkeypatch):
        monkeypatch.setenv("INGEST_RATE_MAX", "30")
        monkeypatch.delenv("INGEST_RATE_WINDOW", raising=False)
        assert resolver_rate_limit("prod") == (30, 60.0)

    def test_janela_zero_com_max_positivo_recusa(self, monkeypatch):
        """Janela <= 0 com max > 0 dividiria por zero no handler."""
        monkeypatch.setenv("INGEST_RATE_MAX", "10")
        monkeypatch.setenv("INGEST_RATE_WINDOW", "0")
        with pytest.raises(ValueError, match="INGEST_RATE_WINDOW"):
            resolver_rate_limit("prod")

    def test_valor_nao_numerico_recusa_com_mensagem(self, monkeypatch):
        monkeypatch.setenv("INGEST_RATE_MAX", "muito")
        with pytest.raises(ValueError, match="INGEST_RATE_MAX"):
            resolver_rate_limit("prod")

    def test_main_passa_rate_limit_ao_criar(self, monkeypatch, tmp_path):
        """O bug B-29 era exatamente este fio: o processo real (`main`) não
        passava rate_limit. Interceptar o criar e conferir o que chega."""
        from redator import ingest as mod_ingest

        ambiente = "hml"
        monkeypatch.setenv("INGEST_ENV", ambiente)
        monkeypatch.delenv("INGEST_RATE_MAX", raising=False)
        monkeypatch.delenv("INGEST_RATE_WINDOW", raising=False)
        monkeypatch.setattr("sys.argv", ["redator.ingest", "--in-dir", str(tmp_path)])
        capturado: dict = {}
        chamado = threading.Event()

        class _ServidorFalso:
            def serve_forever(self):
                chamado.set()  # não bloquear o teste

            def shutdown(self):
                pass

        def _capturar(**kwargs):
            capturado.update(kwargs)
            return _ServidorFalso()

        monkeypatch.setattr(mod_ingest, "criar_ingest_server", _capturar)
        assert mod_ingest.main() == 0
        assert capturado["ambiente"] == ambiente
        assert capturado["rate_limit"] == (RATE_MAX_PADRAO_NAO_LOCAL, 60.0)
        assert chamado.wait(timeout=2), "main() não chegou ao serve_forever"
