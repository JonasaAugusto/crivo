import gzip
import json
import logging
import queue
import socket
import threading
import time
import traceback

import pytest
from pydantic import SecretStr

from crivo.config import ErroConfiguracao
from crivo.rede import (
    Cortado,
    Destino,
    DestinoRecusado,
    ErroRede,
    Limites,
    Politica,
    conferir_ligacao,
    enviar_json,
)

LOCAL = Politica()
CABECALHO = b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n"


def enviar(url, *, politica=LOCAL, prazo=5, corpo=None, maximo=1024 * 1024, **opcoes):
    destino = politica.conferir(url)
    return enviar_json(
        destino, corpo or {}, politica=politica, limites=Limites(prazo, maximo), **opcoes
    )


def falhar(url, **opcoes) -> ErroRede:
    with pytest.raises(ErroRede) as erro:
        enviar(url, **opcoes)
    assert erro.value.__cause__ is erro.value.__context__ is None
    return erro.value


@pytest.fixture
def sem_rede(monkeypatch):
    """Qualquer DNS ou conexão derruba o teste."""

    def _proibido(*_, **__):
        pytest.fail("houve uso de rede")

    monkeypatch.setattr(socket, "getaddrinfo", _proibido)
    monkeypatch.setattr(socket, "socket", _proibido)


@pytest.mark.usefixtures("sem_rede")
class TestPolitica:
    @pytest.mark.parametrize(
        ("url", "destino"),
        [
            ("http://localhost", Destino("http", "localhost", 80, "")),
            ("HTTP://LocalHost:11434/v1", Destino("http", "localhost", 11434, "/v1")),
            ("https://127.0.0.1:8000/a/b/", Destino("https", "127.0.0.1", 8000, "/a/b/")),
            ("http://[::1]:9/x", Destino("http", "::1", 9, "/x")),
        ],
    )
    def test_propria_maquina_em_qualquer_porta(self, url, destino):
        assert LOCAL.conferir(url, com_chave=True) == destino
        assert LOCAL.conferir(str(destino)) == destino
        assert str(destino).lower() == url.lower()

    @pytest.mark.parametrize(
        "url",
        [
            "http://exemplo.com",
            "http://127.0.0.1.exemplo.com",
            "http://localhost.exemplo.com",
            "http://localhost.",
            "http://127.0.0.2",
            "http://192.168.0.10",
            "http://0.0.0.0",
            "http://2130706433",
            "http://0x7f000001",
            "http://0x7f.1",
            "http://0177.0.0.1",
            "http://127.1",
            "http://169.254.169.254/latest",
            "http://[::]",
            "http://[::ffff:169.254.169.254]",
            "http://[fe80::1%25eth0]",
            "ftp://localhost",
            "ws://localhost",
            "file://localhost/x",
        ],
    )
    def test_outros_destinos_sao_recusados_antes_da_rede(self, url):
        with pytest.raises(DestinoRecusado, match="CRIVO_HOSTS_PERMITIDOS") as erro:
            LOCAL.conferir(url)
        assert not erro.value.passageiro

    def test_host_extra_so_com_a_porta_exata(self):
        politica = Politica.de_texto(" API.exemplo.com:443, 10.0.0.5:8080,[2001:db8::1]:80 ")
        assert politica.conferir("https://api.exemplo.com/v1").porta == 443
        assert politica.conferir("http://10.0.0.5:8080").host == "10.0.0.5"
        assert politica.conferir("http://[2001:DB8:0::1]").host == "2001:db8::1"
        for url in (
            "https://api.exemplo.com:8443",
            "http://api.exemplo.com",
            "https://x.api.exemplo.com",
        ):
            with pytest.raises(DestinoRecusado):
                politica.conferir(url)

    def test_lista_vazia_so_aceita_a_propria_maquina(self):
        assert Politica.de_texto("") == Politica.de_texto("  ") == LOCAL

    @pytest.mark.parametrize(
        "item",
        [
            "*",
            "*:443",
            "*.exemplo.com:443",
            "exemplo.com",
            "exemplo.com:",
            "exemplo.com:0",
            "exemplo.com:65536",
            "exemplo.com:*",
            "https://u:segredo@exemplo.com:443",
            "2130706433:80",
            "0.0.0.0:80",
            "169.254.169.254:80",
            "::1:80",
            "",
        ],
    )
    def test_item_malformado_e_apontado_pela_posicao(self, item):
        with pytest.raises(ErroConfiguracao, match="item 2 de CRIVO_HOSTS_PERMITIDOS") as erro:
            Politica.de_texto(f"a.exemplo.com:443,{item}")
        assert "segredo" not in str(erro.value)

    @pytest.mark.parametrize(
        "url",
        [
            "http://usuario:segredo@localhost",
            "http://segredo@localhost",
            "http:/usuario:segredo@localhost",
            "http://localhost?k=segredo",
            "http://localhost/#segredo",
            "http://localhost:segredo",
            "http://localhost:0/segredo",
            "http://localhost:99999/segredo",
            "http://localhost\\@segredo",
            "http://localhost/ segredo",
            "http://local\nhost/segredo",
            "http://[segredo",
            "http://sêgredo.com/segredo",
            "segredo",
            "",
        ],
    )
    def test_url_malformada_ou_com_segredo_nao_e_repetida(self, url):
        with pytest.raises(DestinoRecusado) as erro:
            LOCAL.conferir(url)
        assert "segredo" not in str(erro.value)
        assert erro.value.__context__ is None

    def test_chave_fora_da_maquina_exige_https(self):
        politica = Politica.de_texto("exemplo.com:80,exemplo.com:443")
        assert politica.conferir("http://exemplo.com")
        assert politica.conferir("https://exemplo.com", com_chave=True)
        with pytest.raises(DestinoRecusado, match="https"):
            politica.conferir("http://exemplo.com", com_chave=True)


def test_pedido_e_resposta(servidor_http, monkeypatch):
    for nome in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(nome, "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)

    def atender(conexao):
        conexao.ler_pedido()
        conexao.responder({"olá": [1, 2.5, None]})

    servidor = servidor_http(atender)
    assert enviar(f"{servidor.url}/v1/x", corpo={"fala": "pão"}) == {"olá": [1, 2.5, None]}
    (pedido,) = servidor.pedidos
    assert (pedido.metodo, pedido.caminho, pedido.json) == ("POST", "/v1/x", {"fala": "pão"})
    assert pedido.cabecalhos == {
        "host": f"127.0.0.1:{servidor.porta}",
        "user-agent": "crivo",
        "accept": "application/json",
        "accept-encoding": "identity",
        "content-type": "application/json",
        "connection": "close",
        "content-length": str(len(pedido.corpo)),
    }


def test_url_sem_caminho_usa_a_raiz(servidor_http):
    servidor = servidor_http(lambda c: (c.ler_pedido(), c.responder(1)))
    assert enviar(servidor.url) == 1
    assert servidor.pedidos[0].caminho == "/"


def mudo(conexao):
    conexao.esperar_fim()


def cabecalho_aos_poucos(conexao):
    conexao.pingar(b"HTTP/1.1 200 OK\r\nX-Longo: " + b"a" * 1000)


def corpo_aos_poucos(conexao):
    conexao.ler_pedido()
    conexao.enviar(CABECALHO)
    conexao.pingar(b" " * 1000)


LENTOS = [mudo, cabecalho_aos_poucos, corpo_aos_poucos]


@pytest.mark.parametrize(
    ("lento", "esquema"),
    [
        (mudo, "http"),
        (mudo, "https"),  # preso na abertura da conexão criptografada
        (cabecalho_aos_poucos, "http"),
        (corpo_aos_poucos, "http"),
    ],
)
def test_prazo_vale_para_o_pedido_inteiro(servidor_http, lento, esquema):
    url = servidor_http(lento).url.replace("http:", f"{esquema}:")
    inicio = time.monotonic()
    erro = falhar(url, prazo=1)
    assert 1 <= time.monotonic() - inicio < 1.5
    assert erro.passageiro and "em 1 s" in str(erro)


@pytest.mark.parametrize("lento", LENTOS)
def test_corte_interrompe_em_menos_de_1_s(servidor_http, lento):
    servidor = servidor_http(lento)
    corte = threading.Event()
    cortado_em = []
    relogio = threading.Timer(0.5, lambda: (cortado_em.append(time.monotonic()), corte.set()))
    relogio.start()
    with pytest.raises(Cortado):
        enviar(servidor.url, prazo=20, corte=corte)
    assert time.monotonic() - cortado_em[0] < 1


def test_corte_ja_acionado_nao_abre_conexao(servidor_http):
    servidor = servidor_http(mudo)
    corte = threading.Event()
    corte.set()
    with pytest.raises(Cortado):
        enviar(servidor.url, corte=corte)
    time.sleep(0.1)
    assert servidor.conexoes == 0


def test_servidor_que_nao_le_o_pedido_tambem_respeita_o_prazo(servidor_http):
    inicio = time.monotonic()
    falhar(servidor_http(mudo).url, prazo=1, corpo={"x": "a" * 50_000_000})
    assert time.monotonic() - inicio < 2.5  # inclui montar os 50 MB


@pytest.mark.parametrize(
    ("status", "passageiro"),
    [(400, False), (401, False), (404, False), (408, True), (429, True), (500, True), (503, True)],
)
def test_codigos_de_erro(servidor_http, status, passageiro):
    servidor = servidor_http(lambda c: (c.ler_pedido(), c.responder("corpo", status=status)))
    erro = falhar(servidor.url)
    assert erro.passageiro is passageiro
    assert str(status) in str(erro) and "corpo" not in str(erro)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirecionamento_e_erro_e_o_destino_nao_recebe_conexao(servidor_http, status):
    destino = servidor_http(lambda c: (c.ler_pedido(), c.responder("chegou")))
    origem = servidor_http(
        lambda c: (
            c.ler_pedido(),
            c.responder({}, status=status, cabecalhos={"Location": f"{destino.url}/segredo"}),
        )
    )
    erro = falhar(origem.url)
    assert not erro.passageiro and "não segue redirecionamento" in str(erro)
    assert "segredo" not in str(erro) and str(destino.porta) not in str(erro)
    time.sleep(0.1)
    assert (origem.conexoes, destino.conexoes) == (1, 0)


@pytest.mark.parametrize(
    "corpo",
    [
        b"",
        b"segredo",
        b'{"segredo": NaN}',
        b"[-Infinity]",
        b"[1e999]",
        b"[" * 100_000,
        b"9" * 5000,
        b'"\xff"',
    ],
)
def test_json_invalido(servidor_http, corpo):
    servidor = servidor_http(lambda c: (c.ler_pedido(), c.responder(corpo)))
    erro = falhar(servidor.url)
    assert not erro.passageiro
    assert "JSON válido" in str(erro) and "segredo" not in str(erro)


@pytest.mark.parametrize(
    ("resposta", "passageiro"),
    [(b"", True), (CABECALHO + b"{", True), (b"HTTP/1.1 200 OK\r\n", True), (b"oi\r\n\r\n", False)],
)
def test_conexao_encerrada_antes_do_fim(servidor_http, resposta, passageiro):
    servidor = servidor_http(lambda c: (c.ler_pedido(), c.enviar(resposta)))
    assert falhar(servidor.url).passageiro is passageiro


def sem_fim(conexao):
    conexao.ler_pedido()
    conexao.enviar(b"HTTP/1.1 200 OK\r\n\r\n")
    while not conexao.esperar_fim(0):
        conexao.enviar(b" " * 65536)


def sem_fim_em_blocos(conexao):
    conexao.ler_pedido()
    conexao.enviar(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
    while not conexao.esperar_fim(0):
        conexao.enviar(b"1000\r\n" + b" " * 0x1000 + b"\r\n")


def declara_tamanho_e_nao_envia(conexao):
    conexao.ler_pedido()
    conexao.enviar(b"HTTP/1.1 200 OK\r\nContent-Length: 1048577\r\n\r\n")
    conexao.esperar_fim()


@pytest.mark.parametrize("gigante", [sem_fim, sem_fim_em_blocos, declara_tamanho_e_nao_envia])
def test_resposta_gigante_e_abandonada(servidor_http, gigante):
    inicio = time.monotonic()
    erro = falhar(servidor_http(gigante).url, prazo=20)
    assert time.monotonic() - inicio < 5
    assert not erro.passageiro and "limite de 1048576 bytes" in str(erro)


def test_cabecalho_sem_fim_e_abandonado(servidor_http):
    def atender(conexao):
        conexao.ler_pedido()
        conexao.enviar(b"HTTP/1.1 200 OK\r\nX-Gigante: ")
        while not conexao.esperar_fim(0):
            conexao.enviar(b"a" * 65536)

    inicio = time.monotonic()
    assert not falhar(servidor_http(atender).url, prazo=20).passageiro
    assert time.monotonic() - inicio < 5


def test_resposta_do_tamanho_exato_do_limite_e_aceita(servidor_http):
    servidor = servidor_http(lambda c: (c.ler_pedido(), c.responder(b'"abcd"')))
    assert enviar(servidor.url, maximo=6) == "abcd"
    assert "limite de 5 bytes" in str(falhar(servidor.url, maximo=5))


@pytest.mark.parametrize("compressao", ["gzip", "GZIP", "br", "identity, gzip"])
def test_resposta_compactada_e_recusada_sem_ler_o_corpo(servidor_http, compressao):
    bomba = gzip.compress(b" " * 10_000_000)
    servidor = servidor_http(
        lambda c: (c.ler_pedido(), c.responder(bomba, cabecalhos={"Content-Encoding": compressao}))
    )
    erro = falhar(servidor.url)
    assert not erro.passageiro and "compactada" in str(erro)


@pytest.fixture
def porta_fechada():
    # Reservada e sem escuta: ninguém mais a usa durante o teste.
    with socket.socket() as reserva:
        reserva.bind(("127.0.0.1", 0))
        yield reserva.getsockname()[1]


def test_conexao_recusada(porta_fechada):
    url = f"http://127.0.0.1:{porta_fechada}"
    assert falhar(url).passageiro
    with pytest.raises(ErroRede, match="Confira se ele está ligado") as erro:
        conferir_ligacao(LOCAL.conferir(url), politica=LOCAL)
    assert erro.value.passageiro


def test_conferir_ligacao_nao_envia_nada(servidor_http):
    recebido = queue.SimpleQueue()
    servidor = servidor_http(lambda c: recebido.put(c._sock.recv(1)))
    conferir_ligacao(LOCAL.conferir(servidor.url), politica=LOCAL)
    assert recebido.get(timeout=5) == b""


@pytest.mark.usefixtures("sem_rede")
def test_destino_montado_a_mao_tambem_passa_pela_politica():
    destino = Destino("http", "exemplo.com", 80, "/")
    with pytest.raises(DestinoRecusado):
        enviar_json(destino, {}, politica=LOCAL, limites=Limites(1))
    with pytest.raises(DestinoRecusado):
        conferir_ligacao(destino, politica=LOCAL)


class TestChave:
    SEGREDO = 'sk-"te\\ste/123'
    CHAVE = SecretStr(SEGREDO)

    @pytest.fixture(autouse=True)
    def registros(self, caplog):
        """Nada do que for registrado, em nenhum nível, pode ter a chave."""
        for nome in ("", "httpcore.connection", "httpcore.http11"):
            caplog.set_level(logging.DEBUG, logger=nome)
        yield
        assert not [r for r in caplog.get_records("call") if "ste/123" in r.getMessage()]

    def test_vai_no_cabecalho_e_volta_mascarada(self, servidor_http):
        def atender(conexao):
            recebida = conexao.ler_pedido().cabecalhos["authorization"]
            escapada = "".join(f"\\u{ord(letra):04x}" for letra in self.SEGREDO)
            comeco = json.dumps({"eco": [recebida, 1], recebida: True})[:-1]
            conexao.responder(
                f'{comeco}, "outra": "{escapada}"}}'.encode(), cabecalhos={"X-Eco": recebida}
            )

        servidor = servidor_http(atender)
        assert enviar(servidor.url, chave=self.CHAVE) == {
            "eco": ["Bearer [CHAVE]", 1],
            "Bearer [CHAVE]": True,
            "outra": "[CHAVE]",
        }
        assert servidor.pedidos[0].cabecalhos["authorization"] == f"Bearer {self.SEGREDO}"

    @pytest.mark.parametrize(
        "resposta",
        [
            "HTTP/1.1 401 {0}\r\nX-Eco: {0}\r\nContent-Length: 1\r\n\r\n{0}",
            "HTTP/1.1 302 X\r\nLocation: http://127.0.0.1/{0}\r\nContent-Length: 0\r\n\r\n",
            "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{0}",
            "HTTP/1.1 200 OK\r\nContent-Encoding: {0}\r\n\r\n",
            "HTTP/1.1 200 OK\r\nContent-Length: 9999\r\n\r\n{0}",
            "HTTP/1.1 200 OK\r\n{0} sem dois pontos\r\n\r\n",
            "{0}\r\n\r\n",
            "",
        ],
    )
    def test_nenhum_erro_tem_a_chave_nem_o_corpo(self, servidor_http, resposta):
        bruta = resposta.format(self.SEGREDO).encode()
        servidor = servidor_http(lambda c: (c.ler_pedido(), c.enviar(bruta)))
        erro = falhar(servidor.url, chave=self.CHAVE)
        assert "ste/123" not in f"{erro!r} {''.join(traceback.format_exception(erro))}"
        # Nem nas variáveis das funções que o erro ainda alcança dentro do Crivo.
        quadros = [q for q, _ in traceback.walk_tb(erro.__traceback__)]
        dentro = [q for q in quadros if q.f_globals["__name__"] == "crivo.rede"]
        assert dentro
        assert all("ste/123" not in repr(quadro.f_locals) for quadro in dentro)

    @pytest.mark.usefixtures("sem_rede")
    def test_chave_que_quebraria_o_cabecalho_nao_sai(self):
        with pytest.raises(DestinoRecusado) as erro:
            enviar("http://localhost", chave=SecretStr("sk-segredo\r\nX: 1"))
        assert "segredo" not in str(erro.value)


class TestDNS:
    @pytest.fixture
    def dns(self, monkeypatch):
        """Troca o DNS por respostas em sequência; a última se repete."""
        consultas = []

        def _usar(*respostas):
            def _responder(host, porta, *_, **__):
                consultas.append(host)
                ips = respostas[min(len(consultas), len(respostas)) - 1]
                return [(0, 0, 0, "", (ip, porta)) for ip in ips]

            monkeypatch.setattr(socket, "getaddrinfo", _responder)
            return consultas

        return _usar

    def test_nome_e_resolvido_uma_vez_e_o_ip_conferido_e_o_usado(self, servidor_http, dns):
        servidor = servidor_http(lambda c: (c.ler_pedido(), c.responder("certo")))
        politica = Politica.de_texto(f"bot.exemplo.com:{servidor.porta}")
        consultas = dns(["127.0.0.1"], ["169.254.169.254"])
        url = f"http://bot.exemplo.com:{servidor.porta}"
        assert enviar(url, politica=politica) == "certo"
        assert consultas == ["bot.exemplo.com"]
        assert servidor.pedidos[0].cabecalhos["host"] == f"bot.exemplo.com:{servidor.porta}"
        # No pedido seguinte, a troca de DNS é percebida.
        assert isinstance(falhar(url, politica=politica), DestinoRecusado)
        assert servidor.conexoes == 1

    @pytest.mark.parametrize("ips", [["10.0.0.1"], ["127.0.0.1", "93.184.216.34"], ["2001:db8::1"]])
    def test_localhost_que_aponta_para_fora_e_recusado(self, dns, monkeypatch, ips):
        dns(ips)
        monkeypatch.setattr(socket, "socket", lambda *_: pytest.fail("abriu conexão"))
        erro = falhar("http://localhost")
        assert isinstance(erro, DestinoRecusado) and "fora da própria máquina" in str(erro)

    @pytest.mark.parametrize(
        "ip",
        [
            "169.254.169.254",
            "0.0.0.0",  # noqa: S104
            "224.0.0.1",
            "255.255.255.255",
            "fe80::1%3",
            "::",
            "ff02::1",
            "::ffff:169.254.169.254",
        ],
    )
    def test_enderecos_nunca_permitidos(self, dns, monkeypatch, ip):
        dns(["93.184.216.34", ip])
        monkeypatch.setattr(socket, "socket", lambda *_: pytest.fail("abriu conexão"))
        erro = falhar("http://exemplo.com", politica=Politica.de_texto("exemplo.com:80"))
        assert isinstance(erro, DestinoRecusado) and not erro.passageiro

    def test_localhost_tenta_ipv4_primeiro(self, servidor_http, dns):
        dns(["::1", "127.0.0.1"])
        servidor = servidor_http(lambda c: (c.ler_pedido(), c.responder("ipv4")))
        inicio = time.monotonic()
        assert enviar(f"http://localhost:{servidor.porta}") == "ipv4"
        assert time.monotonic() - inicio < 1

    def test_dns_preso_respeita_o_prazo(self, monkeypatch):
        solto = threading.Event()
        monkeypatch.setattr(socket, "getaddrinfo", lambda *_, **__: [][: solto.wait(20)])
        inicio = time.monotonic()
        assert falhar("http://localhost", prazo=0.5).passageiro
        assert time.monotonic() - inicio < 1
        solto.set()

    def test_nome_inexistente(self, monkeypatch):
        def _falhar(*_, **__):
            raise socket.gaierror(11001, "getaddrinfo failed")

        monkeypatch.setattr(socket, "getaddrinfo", _falhar)
        erro = falhar("http://localhost")
        assert erro.passageiro and "não foi encontrado" in str(erro)
