import json
from dataclasses import FrozenInstanceError

import pytest

from crivo.regra import ErroRegra, RegraComparacao, de_json, para_json

PADRAO = {
    "margem_pp": 10,
    "minimo_cenarios": 50,
    "perda_maxima_pct": 20,
    "metrica": "conversa_aprovada",
    "confianca_pct": 95,
    "versao": 1,
}


def test_regra_padrao():
    assert para_json(RegraComparacao()) == PADRAO


@pytest.mark.parametrize("margem", [1, 10, 15, 50])
def test_ida_e_volta_por_json(margem):
    regra = RegraComparacao(margem_pp=margem)
    assert de_json(json.loads(json.dumps(para_json(regra)))) == regra


def test_regra_pronta_nao_muda():
    with pytest.raises(FrozenInstanceError):
        RegraComparacao().margem_pp = 20


@pytest.mark.parametrize("margem", [0, -1, 51, 10.5, 10.0, True, "10", None])
def test_margem_recusada_mostra_a_faixa(margem):
    for tentar in (
        lambda: RegraComparacao(margem_pp=margem),
        lambda: de_json(PADRAO | {"margem_pp": margem}),
    ):
        with pytest.raises(ErroRegra, match="margem.*inteiro entre 1 e 50"):
            tentar()


@pytest.mark.parametrize(
    ("campo", "valor"),
    [
        ("minimo_cenarios", 49),
        ("minimo_cenarios", 50.0),
        ("perda_maxima_pct", 21),
        ("perda_maxima_pct", -1),
        ("metrica", "custo"),
        ("metrica", ["conversa_aprovada"]),
        ("confianca_pct", 90),
        ("versao", 2),
        ("versao", True),
    ],
)
def test_o_resto_da_regra_nao_pode_ser_afrouxado(campo, valor):
    with pytest.raises(ErroRegra):
        de_json(PADRAO | {campo: valor})


@pytest.mark.parametrize("campo", PADRAO)
def test_json_com_campo_a_menos(campo):
    with pytest.raises(ErroRegra, match="formato"):
        de_json({c: v for c, v in PADRAO.items() if c != campo})


@pytest.mark.parametrize("dados", [PADRAO | {"extra": 1}, {}, [], None, "regra"])
def test_json_que_nao_e_uma_regra(dados):
    with pytest.raises(ErroRegra, match="formato"):
        de_json(dados)
