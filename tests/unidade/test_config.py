import pytest

from crivo.config import Config, ErroConfiguracao, ler_chave

CHAVE = "sk-segredo-de-teste"


@pytest.fixture(autouse=True)
def pasta(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CRIVO_CHAVE_TESTE", raising=False)
    return tmp_path


def test_chave_do_ambiente_vence_a_do_arquivo(pasta, monkeypatch):
    (pasta / ".env").write_text("CRIVO_CHAVE_TESTE=do-arquivo-${HOME}\n", encoding="utf-8")
    assert ler_chave("CRIVO_CHAVE_TESTE").get_secret_value() == "do-arquivo-${HOME}"
    monkeypatch.setenv("CRIVO_CHAVE_TESTE", CHAVE)
    chave = ler_chave("CRIVO_CHAVE_TESTE")
    assert chave.get_secret_value() == CHAVE
    assert CHAVE not in f"{chave} {chave!r}"


@pytest.mark.parametrize(
    "nome", ["AWS_SECRET", "CRIVO_BANCO_URL", "CRIVO_CHAVE_", "crivo_chave_x", CHAVE, ""]
)
def test_nome_fora_do_padrao_e_recusado_sem_ser_repetido(nome, monkeypatch):
    monkeypatch.setenv("AWS_SECRET", CHAVE)
    with pytest.raises(ErroConfiguracao, match="CRIVO_CHAVE_") as erro:
        ler_chave(nome)
    assert CHAVE not in str(erro.value)


@pytest.mark.parametrize("valor", [None, ""])
def test_chave_ausente(valor, monkeypatch):
    if valor is not None:
        monkeypatch.setenv("CRIVO_CHAVE_TESTE", valor)
    with pytest.raises(ErroConfiguracao, match="CRIVO_CHAVE_TESTE não está definida"):
        ler_chave("CRIVO_CHAVE_TESTE")


@pytest.mark.parametrize("sobra", ["\n", "\r\nX-Outro: 1", " ", "\t", "é", "\x7f"])
def test_chave_que_nao_cabe_no_cabecalho_e_recusada_sem_mostrar_o_valor(sobra, monkeypatch):
    monkeypatch.setenv("CRIVO_CHAVE_TESTE", CHAVE + sobra)
    with pytest.raises(ErroConfiguracao, match="CRIVO_CHAVE_TESTE tem") as erro:
        ler_chave("CRIVO_CHAVE_TESTE")
    assert "segredo" not in str(erro.value)


def test_arquivo_ilegivel_nao_mostra_o_conteudo(pasta):
    (pasta / ".env").write_bytes(f"CRIVO_CHAVE_TESTE={CHAVE}\xe9".encode("latin-1"))
    with pytest.raises(ErroConfiguracao, match="UTF-8") as erro:
        ler_chave("CRIVO_CHAVE_TESTE")
    assert erro.value.__context__ is None


@pytest.mark.parametrize(("valor", "lido"), [(None, ""), ("", ""), ("a.com:443", "a.com:443")])
def test_hosts_permitidos_vazio_por_padrao(valor, lido, monkeypatch):
    monkeypatch.setenv("CRIVO_BANCO_URL", "postgresql://x")
    monkeypatch.delenv("CRIVO_HOSTS_PERMITIDOS", raising=False)
    if valor is not None:
        monkeypatch.setenv("CRIVO_HOSTS_PERMITIDOS", valor)
    assert Config.carregar().hosts_permitidos == lido
