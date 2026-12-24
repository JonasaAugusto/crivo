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


# Critérios do juiz

DOIS = ("respondeu-ao-pedido", "foi-cordial")


def com_juiz(*criterios, versao=2) -> RegraComparacao:
    return RegraComparacao(versao=versao, criterios_juiz=criterios)


def test_sem_juiz_o_json_e_o_mesmo_byte_a_byte():
    antes = (
        '{"margem_pp": 10, "minimo_cenarios": 50, "perda_maxima_pct": 20, '
        '"metrica": "conversa_aprovada", "confianca_pct": 95, "versao": 1}'
    )
    assert json.dumps(para_json(RegraComparacao())) == antes
    assert de_json(json.loads(antes)) == RegraComparacao()


@pytest.mark.parametrize("criterios", [DOIS[:1], DOIS])
def test_regra_com_juiz_vai_e_volta(criterios):
    regra = com_juiz(*criterios)
    dados = json.loads(json.dumps(para_json(regra)))
    assert dados == PADRAO | {"versao": 2, "criterios_juiz": list(criterios)}
    assert de_json(dados) == regra


@pytest.mark.parametrize(
    "criar",
    [
        lambda: com_juiz(),
        lambda: com_juiz(DOIS[0], versao=1),
        lambda: com_juiz(DOIS[0], DOIS[0]),
        lambda: com_juiz(*DOIS, "terceiro"),
        lambda: com_juiz("Foi Cordial"),
        lambda: com_juiz(1),
        lambda: RegraComparacao(versao=2, criterios_juiz="foi-cordial"),
        lambda: RegraComparacao(versao=3),
        lambda: de_json(PADRAO | {"criterios_juiz": []}),
        lambda: de_json(PADRAO | {"versao": 2, "criterios_juiz": []}),
        lambda: de_json(PADRAO | {"versao": 2, "criterios_juiz": "foi-cordial"}),
        lambda: de_json(PADRAO | {"criterios_juiz": ["foi-cordial"]}),
    ],
)
def test_regra_com_juiz_malformada(criar):
    with pytest.raises(ErroRegra):
        criar()
