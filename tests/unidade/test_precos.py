import json
from decimal import Decimal
from pathlib import Path

import pytest

from crivo.precos import (
    PERFIL_ROTEIRO,
    ErroPrecos,
    PerfilChamada,
    Preco,
    TabelaPrecos,
    calcular_custo,
    carregar_precos,
    conferir_declaracao,
)

RAIZ = Path(__file__).parents[2]
PAGO = Preco(Decimal("0.15"), Decimal("0.60"))
TABELA = TabelaPrecos(
    "USD", {"pago": PAGO, "gratis": Preco(Decimal(0), Decimal(0))}, "meus-precos.yaml"
)


@pytest.fixture
def gravar(tmp_path):
    def _gravar(conteudo: str) -> Path:
        caminho = tmp_path / "precos.yaml"
        caminho.write_text(conteudo, encoding="utf-8")
        return caminho

    return _gravar


def tabela_com(entrada: str, nome: str = "x") -> str:
    campos = f"{{entrada_por_milhao: {entrada}, saida_por_milhao: 1}}"
    return f"moeda: USD\nmodelos:\n  {nome}: {campos}\n"


def declarar(**campos) -> PerfilChamada:
    padrao = {"modelo": None, "max_entrada": None, "max_saida": None, "tabela": None, "teto": None}
    return conferir_declaracao(**padrao | campos)


@pytest.mark.parametrize("escrito", ["0.15", '"0.15"', "0.150", '"0.150"'])
def test_texto_e_numero_viram_o_mesmo_decimal(gravar, escrito):
    preco = carregar_precos(gravar(tabela_com(escrito))).modelos["x"]
    assert preco == Preco(Decimal("0.15"), Decimal(1))


@pytest.mark.parametrize(
    "escrito",
    [
        "-1",
        '"-1"',
        ".nan",
        '"NaN"',
        ".inf",
        '"Infinity"',
        "abc",
        '"0,15"',
        '"1_000"',
        '"٣"',
        "true",
        "null",
        "[1]",
        "2026-01-01",
        "1000001",
        "0.1234567890123456",
        '""',
    ],
)
def test_preco_invalido_aponta_arquivo_modelo_e_campo(gravar, escrito):
    caminho = gravar(tabela_com(escrito, "meu-modelo"))
    with pytest.raises(ErroPrecos) as erro:
        carregar_precos(caminho)
    assert str(caminho) in str(erro.value)
    assert "modelo meu-modelo, campo entrada_por_milhao: " in str(erro.value)


@pytest.mark.parametrize(
    ("conteudo", "trecho"),
    [
        ("moeda: USD\nmodelos: {x: {entrada_por_milhao: 1}}", "campo saida_por_milhao: campo obri"),
        (
            "moeda: USD\nmodelos: {x: {entrada_por_milhao: 1, saida_por_milhao: 1, cache: 1}}",
            "modelo x, campo cache: campo desconhecido",
        ),
        ("moeda: USD\nmodelos: {}\nextra: 1", "campo extra: campo desconhecido"),
        ("moeda: USD\nmodelos: {x: 3}", "modelo x: deve ser um mapa"),
        ("moeda: USD\nmodelos: [x]", "campo modelos: deve ser um mapa"),
        ("moeda: usd\nmodelos: {}", "campo moeda: deve ter três letras"),
        ("modelos: {}", "campo moeda: campo obrigatório ausente"),
        (tabela_com("1", "4.1"), "modelo 4.1: o nome precisa ser um texto"),
        (tabela_com("1", '"a\\0b"'), "caractere invisível"),
        (tabela_com("1", "roteiro"), "reservado"),
        ("moeda: [", "YAML inválido"),
        ("- 1", "a raiz precisa ser um mapa"),
    ],
)
def test_arquivo_invalido(gravar, conteudo, trecho):
    with pytest.raises(ErroPrecos) as erro:
        carregar_precos(gravar(conteudo))
    assert "precos.yaml: " in str(erro.value) or "precos.yaml:\n" in str(erro.value)
    assert trecho in str(erro.value)


def test_arquivo_ausente(tmp_path):
    with pytest.raises(ErroPrecos, match="nada.yaml: o arquivo não existe"):
        carregar_precos(tmp_path / "nada.yaml")


def test_exemplo_e_valido_e_ficticio():
    caminho = RAIZ / "precos.exemplo.yaml"
    tabela = carregar_precos(caminho)
    assert all(nome.startswith("modelo-ficticio-") for nome in tabela.modelos)
    assert "FICTÍCIO" in caminho.read_text(encoding="utf-8").splitlines()[0]


def test_ida_e_volta_pelo_json_guarda_texto():
    tabela = TabelaPrecos("BRL", {"m": Preco(Decimal("1E-7"), Decimal("0.10"))})
    dados = json.loads(json.dumps(tabela.para_json()))
    assert dados["modelos"]["m"] == {"entrada_por_milhao": "0.0000001", "saida_por_milhao": "0.10"}
    assert TabelaPrecos.de_json(dados) == tabela


@pytest.mark.parametrize("dados", [None, [], {}, {"moeda": "USD", "modelos": {"m": {}}}])
def test_json_gravado_invalido(dados):
    with pytest.raises(ErroPrecos, match="tabela de preços gravada"):
        TabelaPrecos.de_json(dados)


def test_custo_exato_e_arredondado_para_cima():
    assert calcular_custo(PAGO, 1000, 500) == Decimal("0.00045")
    assert calcular_custo(PAGO, 0, 0) == 0
    # 0,01 por milhão x 1 token = 0,00000001; metade disso ainda ocupa a última casa.
    assert calcular_custo(Preco(Decimal("0.005"), Decimal(0)), 1, 0) == Decimal("0.00000001")
    assert calcular_custo(Preco(Decimal("1E-300"), Decimal(1)), 1, 0) == Decimal("0.00000001")
    maior = calcular_custo(Preco(Decimal(10**6), Decimal(10**6)), 2**31 - 1, 2**31 - 1)
    assert maior == 2 * (2**31 - 1)


def test_pior_caso_cobre_qualquer_uso_dentro_dos_maximos():
    perfil = PerfilChamada("m", Preco(Decimal("0.123"), Decimal("0.457")), 37, 41)
    usos = [calcular_custo(perfil.preco, e, s) for e in range(38) for s in range(42)]
    assert max(usos) == perfil.pior_caso()
    assert PerfilChamada().pior_caso() == PERFIL_ROTEIRO.pior_caso() == 0


def test_declaracoes_aceitas():
    assert declarar() == PerfilChamada()
    assert declarar(modelo="gratis", tabela=TABELA).pior_caso() == 0
    pago = declarar(modelo="pago", tabela=TABELA, teto=Decimal("1.5"), max_entrada=10, max_saida=20)
    assert pago == PerfilChamada("pago", PAGO, 10, 20)


@pytest.mark.parametrize(
    ("campos", "trechos"),
    [
        ({"modelo": "X"}, ["O modelo X não tem preço cadastrado", "arquivo de preços"]),
        (
            {"modelo": "X", "tabela": TABELA},
            ["O modelo X não tem preço cadastrado", "meus-precos.yaml", "preço 0"],
        ),
        ({"modelo": "pago", "tabela": TABELA}, ["teto", "de entrada", "de saída"]),
        (
            {"modelo": "pago", "tabela": TABELA, "teto": Decimal(1), "max_entrada": 1},
            ["máximo de tokens de saída"],
        ),
        (
            {"modelo": "pago", "tabela": TABELA, "max_entrada": 1, "max_saida": 1},
            ["o teto de custo"],
        ),
        ({"teto": Decimal(1)}, ["exige declarar o modelo"]),
        ({"max_saida": 1}, ["exigem declarar o modelo"]),
        ({"modelo": "gratis", "tabela": TABELA, "max_entrada": 0}, ["entre 1 e 2147483647"]),
        ({"modelo": "gratis", "tabela": TABELA, "max_saida": 2**31}, ["entre 1 e 2147483647"]),
    ],
)
def test_declaracoes_recusadas(campos, trechos):
    with pytest.raises(ErroPrecos) as erro:
        declarar(**campos)
    for trecho in trechos:
        assert trecho in str(erro.value)


@pytest.mark.parametrize("teto", ["0", "-1", "NaN", "sNaN", "Infinity", "1E+20", "0.000000001"])
def test_teto_invalido(teto):
    with pytest.raises(ErroPrecos, match="teto"):
        declarar(modelo="gratis", tabela=TABELA, teto=Decimal(teto))


@pytest.mark.parametrize("papel", ["agente", "cliente simulado"])
@pytest.mark.parametrize(
    "campos",
    [
        {"modelo": "X"},
        {"modelo": "X", "tabela": TABELA},
        {"modelo": "pago", "tabela": TABELA},
        {"modelo": "gratis", "tabela": TABELA, "max_saida": 0},
        {"teto": Decimal(1)},
        {"max_entrada": 1},
    ],
)
def test_recusa_diz_de_quem_e_o_modelo_a_corrigir(papel, campos):
    with pytest.raises(ErroPrecos, match=f"do {papel}"):
        declarar(papel=papel, **campos)
