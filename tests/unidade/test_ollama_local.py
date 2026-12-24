"""Nenhum teste daqui fala com o Ollama de verdade: o servidor é falso, em porta livre."""

import socket

import pytest

from crivo import ollama_local
from crivo.ollama_local import GIB, ErroOllama, ModeloUnico, memoria_livre_agora
from crivo.rede import ErroRede

MODELO = "qwen3.5:9b"
DIGEST = "ab" * 32


class OllamaFalso:
    """Guarda o que está na memória e só sabe descarregar."""

    def __init__(self, servidor_http):
        self.instalados = [{"name": MODELO, "model": MODELO, "digest": DIGEST}]
        self.carregados = []
        self.teimoso = False  # não descarrega
        self.ao_listar = lambda: None
        self.servidor = servidor_http(self._atender)
        self.url = f"{self.servidor.url}/v1"

    def _atender(self, conexao):
        pedido = conexao.ler_pedido()
        if (pedido.metodo, pedido.caminho) == ("GET", "/api/tags"):
            conexao.responder({"models": self.instalados})
        elif (pedido.metodo, pedido.caminho) == ("GET", "/api/ps"):
            carregados = list(self.carregados)
            self.ao_listar()
            conexao.responder({"models": [{"name": nome, "model": nome} for nome in carregados]})
        elif (pedido.metodo, pedido.caminho) == ("POST", "/api/generate"):
            assert pedido.json == {"model": MODELO, "keep_alive": 0}
            if MODELO in self.carregados and not self.teimoso:
                self.carregados.remove(MODELO)
            conexao.responder({"model": MODELO, "done": True, "done_reason": "unload"})
        else:
            conexao.responder({"error": "não previsto"}, status=404)

    @property
    def caminhos(self):
        return [pedido.caminho for pedido in self.servidor.pedidos]


@pytest.fixture
def ollama(servidor_http):
    falso = OllamaFalso(servidor_http)
    yield falso
    assert "/api/pull" not in falso.caminhos
    assert set(falso.caminhos) <= {"/api/tags", "/api/ps", "/api/generate"}


def abrir(ollama, modelo=MODELO, *, livre=8 * GIB, **opcoes):
    tempos = {"espera": 0.1, "espera_saida": 0.1, "intervalo": 0.01} | opcoes
    return ModeloUnico(ollama.url, modelo, memoria_livre=lambda: livre, **tempos)


def test_entra_com_o_digest_e_sai_descarregado(ollama):
    with abrir(ollama) as m:
        assert m.digest == DIGEST
        ollama.carregados.append(MODELO)  # como faria o primeiro pedido do juiz
    assert ollama.carregados == []
    # A saída é conferida depois do pedido de descarga.
    assert ollama.caminhos == ["/api/tags", "/api/ps", "/api/generate", "/api/ps"]


@pytest.mark.parametrize("erro", [RuntimeError, KeyboardInterrupt])
def test_descarrega_depois_de_erro_ou_ctrl_c(ollama, erro):
    with pytest.raises(erro), abrir(ollama):
        ollama.carregados.append(MODELO)
        raise erro
    assert ollama.carregados == []


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.0.9:11434/v1",
        "http://ollama.exemplo.com:11434/v1",
        "http://0.0.0.0:11434/v1",
        "http://2130706433:11434/v1",
        "http://127.0.0.1@ollama.exemplo.com/v1",
        "https://127.0.0.1:11434/v1",
        "ftp://127.0.0.1/v1",
    ],
)
def test_endereco_de_fora_e_recusado_sem_conectar(url, monkeypatch):
    monkeypatch.setenv("CRIVO_HOSTS_PERMITIDOS", "ollama.exemplo.com:11434,192.168.0.9:11434")
    monkeypatch.setattr(socket, "socket", lambda *_: pytest.fail("abriu uma conexão"))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_: pytest.fail("consultou o DNS"))
    with pytest.raises(ErroOllama, match="da própria máquina"):
        ModeloUnico(url, MODELO)


def test_modelo_com_cloud_no_nome_e_recusado_sem_conectar(ollama):
    for nome in ("qwen3.5:397b-cloud", "gpt-oss:20B-Cloud"):
        with pytest.raises(ErroOllama, match="nuvem"):
            abrir(ollama, nome)
    assert ollama.caminhos == []


@pytest.mark.parametrize("campo", ["remote_model", "remote_host"])
def test_modelo_remoto_com_nome_comum_e_recusado(ollama, campo):
    ollama.instalados[0][campo] = "https://ollama.exemplo.com"
    with pytest.raises(ErroOllama, match="nuvem"), abrir(ollama):
        pytest.fail("entrou")
    assert ollama.caminhos == ["/api/tags"]


def test_modelo_ausente_nao_e_baixado(ollama):
    ollama.instalados[0] |= {"name": "qwen3.5:9b-outro", "model": "qwen3.5:9b-outro"}
    with pytest.raises(ErroOllama, match="ollama pull qwen3.5:9b"), abrir(ollama):
        pytest.fail("entrou")
    assert ollama.caminhos == ["/api/tags"]


def test_nome_sem_etiqueta_vale_por_latest(ollama):
    ollama.instalados.append({"name": "meu:latest", "digest": "cd" * 32})
    assert abrir(ollama, "meu")._conferir_modelo() == "cd" * 32


@pytest.mark.parametrize("outro", ["llama3:8b", MODELO])
def test_modelo_de_outro_trabalho_nao_e_descarregado(ollama, outro):
    """Nem quando é o mesmo modelo: não há como saber de quem ele é."""
    ollama.carregados.append(outro)
    with pytest.raises(ErroOllama, match="outro trabalho na memória"), abrir(ollama):
        pytest.fail("entrou")
    assert ollama.carregados == [outro]
    assert "/api/generate" not in ollama.caminhos
    assert ollama.caminhos.count("/api/ps") > 1


def test_espera_o_outro_trabalho_acabar(ollama):
    ollama.carregados.append("llama3:8b")

    def terminar_na_terceira():
        if ollama.caminhos.count("/api/ps") == 3:
            ollama.carregados.clear()

    ollama.ao_listar = terminar_na_terceira
    with abrir(ollama, espera=10):
        assert ollama.caminhos.count("/api/ps") == 4


def test_na_saida_so_o_nosso_sai(ollama):
    with abrir(ollama):
        ollama.carregados += [MODELO, "llama3:8b"]
    assert ollama.carregados == ["llama3:8b"]


def test_modelo_que_nao_sai_vira_erro_com_o_comando(ollama):
    ollama.teimoso = True
    with pytest.raises(ErroOllama, match="ollama stop qwen3.5:9b"), abrir(ollama):
        ollama.carregados.append(MODELO)


def test_falha_na_saida_nao_esconde_o_erro_original(ollama):
    ollama.teimoso = True
    with pytest.raises(RuntimeError, match="original") as erro, abrir(ollama):
        ollama.carregados.append(MODELO)
        raise RuntimeError("original")
    assert "ollama stop" in erro.value.__notes__[0]


def test_pouca_memoria_impede_de_comecar(ollama):
    with abrir(ollama, livre=6 * GIB):
        pass
    antes = len(ollama.caminhos)
    with pytest.raises(ErroOllama, match="só começa com 6 GB"), abrir(ollama, livre=6 * GIB - 1):
        pytest.fail("entrou")
    assert "/api/generate" not in ollama.caminhos[antes:]


def test_folga(ollama):
    assert abrir(ollama, livre=2 * GIB).folga()
    assert not abrir(ollama, livre=2 * GIB - 1).folga()


def test_memoria_desta_maquina():
    assert 0 < memoria_livre_agora() < 2**50


def test_memoria_no_linux():
    texto = "MemTotal:       16000000 kB\nMemFree:  100 kB\nMemAvailable:    8000000 kB\n"
    assert ollama_local._ler_meminfo(texto) == 8_000_000 * 1024
    with pytest.raises(ValueError, match="MemAvailable"):
        ollama_local._ler_meminfo("MemTotal: 1 kB\n")


@pytest.mark.parametrize("corpo", [[], {}, {"models": None}, {"models": ["x"]}])
def test_servidor_que_nao_e_o_ollama(servidor_http, corpo):
    def atender(conexao):
        conexao.ler_pedido()
        conexao.responder(corpo)

    with pytest.raises(ErroOllama, match="não parece ser o Ollama"):
        ModeloUnico(servidor_http(atender).url, MODELO).__enter__()


def test_servidor_desligado_ou_que_cai(servidor_http):
    with socket.create_server(("127.0.0.1", 0)) as livre:
        porta = livre.getsockname()[1]
    with pytest.raises(ErroRede, match="não foi possível conectar"):
        ModeloUnico(f"http://127.0.0.1:{porta}/v1", MODELO).__enter__()
    caido = servidor_http(lambda conexao: conexao.ler_pedido())
    with pytest.raises(ErroRede, match="caiu"):
        ModeloUnico(caido.url, MODELO).__enter__()


def test_redirecionamento_nao_e_seguido(servidor_http):
    def atender(conexao):
        conexao.ler_pedido()
        conexao.responder({}, status=302, cabecalhos={"Location": "http://ollama.exemplo.com/"})

    with pytest.raises(ErroRede, match="redirecionamento"):
        ModeloUnico(servidor_http(atender).url, MODELO).__enter__()
