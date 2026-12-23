import re

import pytest
import yaml

from crivo import yaml_seguro
from crivo.yaml_seguro import ErroYaml, ler_mapa


@pytest.fixture
def erro_de(tmp_path):
    def _erro_de(conteudo):
        caminho = tmp_path / "a.yaml"
        caminho.write_text(conteudo, encoding="utf-8")
        with pytest.raises(ErroYaml) as info:
            ler_mapa(caminho)
        return info.value

    return _erro_de


@pytest.mark.parametrize(
    ("conteudo", "linha", "coluna", "trecho"),
    [
        ("a: 1\nb: c: d\n", 2, 5, "dois-pontos"),
        ("a: [1, 2\nb: 3\n", 2, 2, "',' ou ']'"),
        ("a: {b: 1\n", 2, 1, "',' ou '}', mas foi encontrado o fim do arquivo"),
        ("a:\n\tb: 1\n", 2, 1, "tabulação"),
        ('a: "sem fim\n', 2, 1, "aspas abertas"),
        ("a: *nada\n", 1, 4, "o alias 'nada' não foi definido"),
        ("a: 1\n---\nb: 2\n", 2, 1, "mais de um documento"),
        ('a: "\\q"\n', 1, 6, "escape desconhecido"),
        ('a: "\\xZZ"\n', 1, 7, "escape incompleto"),
        ("a: @b\n", 1, 4, "o caractere '@'"),
        ("a: 1\nb\n", 3, 1, "faltou ':'"),
        ("a: - b\n", 1, 4, "item de lista"),
        ("- a\nb: 1\n", 2, 1, "estrutura incorreta"),
        ("a: 1\n? [b]\n: 2\n", 2, 3, "nome de campo"),
        ("<<: 1\n", 1, 5, "'<<' só aceita"),
        ("a: !coisa 1\n", 1, 4, "tag não permitida"),
        ("a: 1\na: 2\n", 2, 1, "chave repetida: a"),
        ("a: 1\nb: \x07\n", 2, 4, "caractere proibido '\\x07'"),
    ],
)
def test_erro_informa_posicao_e_explicacao(erro_de, conteudo, linha, coluna, trecho):
    mensagem = str(erro_de(conteudo))
    assert mensagem.startswith(f"YAML inválido na linha {linha}, coluna {coluna}: ")
    assert trecho in mensagem
    assert not re.search(r"\b(expected|found|but|not|the|while)\b", mensagem)


@pytest.mark.parametrize(
    "valor", ["2026-13-45", "!!bool talvez", "!!timestamp x", '!!int ""', '"\\UFFFFFFFF"']
)
def test_valor_impossivel_tem_mensagem_generica(erro_de, valor):
    erro = erro_de(f"a: {valor}\n")
    assert str(erro) == "valor inválido no YAML; confira datas, números e tags"
    assert erro.__cause__ is not None


@pytest.mark.parametrize("problema", ["the parser is confused by 'x'", None])
def test_problema_desconhecido_nao_mostra_o_original(erro_de, monkeypatch, problema):
    original = yaml.MarkedYAMLError("while testing", None, problema, None)

    def falhar(_):
        raise original

    monkeypatch.setattr(yaml_seguro, "_construir", falhar)
    erro = erro_de("a: 1\n")
    assert str(erro) == "YAML inválido: sintaxe inválida"
    assert erro.__cause__ is original


def test_trecho_repetido_na_mensagem_e_curto(erro_de):
    assert len(str(erro_de(f"a: *{'x' * 5000}\n"))) < 150


@pytest.mark.parametrize(
    ("falha", "mensagem"),
    [
        (FileNotFoundError(2, "No such file"), "o arquivo não existe"),
        (PermissionError(13, "Permission denied"), "sem permissão para ler o arquivo"),
        (OSError(5, "Input/output error"), "não foi possível ler o arquivo"),
    ],
)
def test_arquivo_que_nao_abre(tmp_path, monkeypatch, falha, mensagem):
    def abrir(*_):
        raise falha

    monkeypatch.setattr("pathlib.Path.open", abrir)
    with pytest.raises(ErroYaml) as info:
        ler_mapa(tmp_path / "a.yaml")
    assert str(info.value) == mensagem


def test_mapa_valido(tmp_path):
    caminho = tmp_path / "a.yaml"
    caminho.write_text("\ufeffpreço: 1.5\n", encoding="utf-8")
    assert ler_mapa(caminho) == {"preço": 1.5}
