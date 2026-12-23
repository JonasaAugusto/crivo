import pytest

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.config_remota import ConfigHttp, carregar_agente_remoto

SEGREDO = "sk-ficticio-123456"
HTTP = "tipo: http\nurl: http://127.0.0.1:8010/responder\n"


@pytest.fixture
def ler(tmp_path):
    def _ler(texto, carregar=carregar_agente_remoto):
        caminho = tmp_path / "agente.yaml"
        caminho.write_text(texto, encoding="utf-8")
        return carregar(caminho)

    return _ler


@pytest.fixture
def recusar(ler):
    """Confere que o arquivo é recusado e devolve a mensagem."""

    def _recusar(texto, *esperados, carregar=carregar_agente_remoto):
        with pytest.raises(ErroConfiguracaoAgente) as erro:
            ler(texto, carregar)
        mensagem = str(erro.value)
        assert "agente.yaml" in mensagem
        for esperado in esperados:
            assert esperado in mensagem
        # Nem na mensagem nem nos erros encadeados, que um traceback mostraria.
        encadeado = erro.value
        while encadeado is not None:
            assert SEGREDO not in repr(encadeado)
            encadeado = encadeado.__cause__ or encadeado.__context__
        return mensagem

    return _recusar


def test_agente_http(ler):
    assert ler(HTTP) == ConfigHttp("http://127.0.0.1:8010/responder")
    com_chave = ler(HTTP + "chave_env: CRIVO_CHAVE_BOT\n")
    assert com_chave.chave_env == "CRIVO_CHAVE_BOT"


@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        ("url: http://127.0.0.1:1\n", "campo tipo: deve ser http"),
        ("tipo: grpc\nurl: http://127.0.0.1:1\n", "campo tipo"),
        ("tipo: [http]\n", "campo tipo"),
        ("tipo: http\n", "campo url: campo obrigatório ausente"),
        ("tipo: http\nurl: 8010\n", "campo url: deve ser um texto"),
        (HTTP + "metodo: GET\n", "campo metodo: campo desconhecido"),
        (HTTP + "1: x\n", "campo 1: o nome do campo precisa ser um texto"),
        ("- http\n", "a raiz precisa ser um mapa"),
        ("tipo: http\nurl: ftp://127.0.0.1/x\n", "campo url: a URL precisa começar com http"),
    ],
)
def test_arquivo_invalido_diz_o_campo(recusar, texto, esperado):
    recusar(texto, esperado)


def test_arquivo_ausente(tmp_path):
    with pytest.raises(ErroConfiguracaoAgente, match="nao-existe.yaml: o arquivo não existe"):
        carregar_agente_remoto(tmp_path / "nao-existe.yaml")


@pytest.mark.parametrize(
    "campo", ["chave", "api_key", "token", "authorization", "Authorization", "API-Key", "senha"]
)
def test_segredo_no_arquivo_e_recusado(recusar, campo):
    recusar(f"{HTTP}{campo}: {SEGREDO}\n", f"campo {campo}", "`chave_env`", "CRIVO_CHAVE_*")


@pytest.mark.parametrize(
    "texto",
    [
        f"{HTTP}chave_env: {SEGREDO}\n",
        f"{HTTP}cabecalhos: {{Authorization: {SEGREDO}}}\n",
        f"tipo: {SEGREDO}\nurl: http://127.0.0.1:1\n",
        f"tipo: http\nurl: http://bot:{SEGREDO}@127.0.0.1/x\n",
        f"tipo: http\nurl: http://127.0.0.1/x?chave={SEGREDO}\n",
        f"tipo: http\nurl: 'http://127.0.0.1/{SEGREDO} x'\n",
    ],
)
def test_segredo_no_campo_errado_nao_e_repetido(recusar, texto):
    recusar(texto)


def test_chave_so_vai_para_fora_da_maquina_por_https(ler, recusar):
    fora = "tipo: http\nurl: {}://bot.exemplo.com/x\nchave_env: CRIVO_CHAVE_BOT\n"
    recusar(fora.format("http"), "campo url", "https://")
    # A lista de servidores permitidos é conferida ao conectar, e não na leitura.
    assert ler(fora.format("https")).url == "https://bot.exemplo.com/x"
