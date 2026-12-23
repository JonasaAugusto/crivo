import socket

import pytest

from crivo.config import ErroConfiguracao
from crivo.rede import Destino, DestinoRecusado, Politica

LOCAL = Politica()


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
