"""O que a comparação diz a uma pessoa e a uma máquina."""

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from crivo.comparacao import (
    ConversaAvaliada,
    CriterioAvaliado,
    Entrada,
    FalhaCritica,
    comparar,
)
from crivo.regra import RegraComparacao
from crivo.relatorio import AVISO_PLANTADO, Cabecalho, em_json

CABECALHO = Cabecalho(
    base="base-1",
    nova="base-1",
    agentes={"A": "bot:um", "B": "bot:dois"},
    repeticoes=1,
    intercaladas=True,
    aviso="Modo simulado.",
)
LETRAS = {"P": "passou", "F": "falhou", "N": "nao_avaliavel"}


def entrada(*grupos: tuple[int, str, str], custo=None, latencia=None, **campos) -> Entrada:
    """Cada grupo é (quantos cenários, conversas de A, conversas de B), uma letra por conversa."""
    conversas, numero = [], 0
    for quantos, a, b in grupos:
        for _ in range(quantos):
            for lado, letras in (("A", a), ("B", b)):
                conversas += [
                    ConversaAvaliada(
                        id=f"c{numero}-{lado}-{i}",
                        cenario=f"c{numero:02}",
                        lado=lado,
                        repeticao=i,
                        situacao="valida",
                        criterios=(CriterioAvaliado("pedido", LETRAS[letra], False, "texto"),),
                        custo=custo and custo[lado],
                        latencia_ms=latencia and latencia[lado],
                    )
                    for i, letra in enumerate(letras)
                ]
            numero += 1
    base = Entrada(
        regra=RegraComparacao(),
        simulado=True,
        moeda="BRL",
        cliente_aprovado=True,
        total=len(conversas),
        conversas=tuple(conversas),
    )
    return replace(base, **campos)


def critica(numero: int = 0, **campos) -> FalhaCritica:
    base = FalhaCritica(
        cenario=f"cenario-{numero}",
        criterio="nao-confirmou",
        conversa=f"conversa-{numero}",
        evidencia="confirmou o pedido",
        repeticoes=1,
        situacao="valida",
        tipo="nova",
        impede=True,
    )
    return replace(base, **campos)


def com_criticas(*criticas: FalhaCritica):
    """Aprovada pela média, e impedida pelas falhas críticas dadas."""
    return replace(
        comparar(entrada((50, "P", "P"))),
        veredito="inconclusivo",
        motivos=("falha_critica",),
        criticas=criticas,
    )


def lido(comparacao, cabecalho=CABECALHO) -> dict:
    return json.loads(em_json(cabecalho, comparacao, "BRL"))


REGRESSAO = [(40, "P", "P"), (10, "P", "F")]


def test_json_inteiro_de_um_caso():
    custo = {"A": Decimal("0.01"), "B": Decimal("0.03")}
    comparacao = comparar(entrada(*REGRESSAO, custo=custo))
    dados = lido(comparacao)
    diferenca = {
        "cenarios": 50,
        "valor": -0.2,
        "inferior": pytest.approx(-0.3148, abs=1e-4),
        "superior": pytest.approx(-0.0852, abs=1e-4),
        "confianca_pct": 95,
        "metodo": "t",
        "pioraram": 10,
        "melhoraram": 0,
        "minima_detectavel": pytest.approx(0.1633, abs=1e-3),
    }
    ps = {medida.nome: (medida.p, medida.p_holm) for medida in comparacao.secundarias}
    assert dados == {
        "formato": 1,
        "veredito": "regressao",
        "codigo": 1,
        "motivos": [],
        "explicacoes": [],
        "base": "base-1",
        "nova": "base-1",
        "agentes": {"A": "bot:um", "B": "bot:dois"},
        "repeticoes": 1,
        "intercaladas": True,
        "aviso": "Modo simulado.",
        "demonstracao": None,
        "faltam_conversas": 0,
        "regra": {
            "margem_pp": 10,
            "minimo_cenarios": 50,
            "perda_maxima_pct": 20,
            "metrica": "conversa_aprovada",
            "confianca_pct": 95,
            "versao": 1,
        },
        "cenarios": 50,
        "fora": [],
        "diferenca": diferenca,
        "contando_perdidas": diferenca,
        "faltam": None,
        "lados": {
            lado: {
                "conversas": 50,
                "aprovadas": aprovadas,
                "perdidas": {"simulador_invalido": 0, "erro_simulador": 0, "nao_avaliavel": 0},
            }
            for lado, aprovadas in (("A", 50), ("B", 40))
        },
        "criticas_total": 0,
        "criticas": [],
        "moeda": "BRL",
        "secundarias": [
            {
                "nome": "pedido",
                "unidade": "pp",
                "cenarios": 50,
                "sem_dado": 0,
                "a": 1.0,
                "b": 0.8,
                "diferenca": -0.2,
                "intervalo": [diferenca["inferior"], diferenca["superior"]],
                "p": ps["pedido"][0],
                "p_holm": ps["pedido"][1],
            },
            {
                "nome": "custo",
                "unidade": "moeda",
                "cenarios": 50,
                "sem_dado": 0,
                "a": "0.01",
                "b": "0.03",
                "diferenca": "0.02",
                "intervalo": ["0.02", "0.02"],
                "p": ps["custo"][0],
                "p_holm": ps["custo"][1],
            },
            {
                "nome": "latencia",
                "unidade": "ms",
                "cenarios": 0,
                "sem_dado": 50,
                "a": None,
                "b": None,
                "diferenca": None,
                "intervalo": None,
                "p": None,
                "p_holm": None,
            },
        ],
    }


def test_json_igual_para_a_mesma_entrada_e_com_campos_em_ordem_fixa():
    textos = {em_json(CABECALHO, comparar(entrada(*REGRESSAO)), "BRL") for _ in range(2)}
    trocado = replace(CABECALHO, agentes={"B": "bot:dois", "A": "bot:um"})
    textos.add(em_json(trocado, comparar(entrada(*REGRESSAO)), "BRL"))
    (texto,) = textos
    assert texto.endswith("}\n")


def test_json_de_execucao_incompleta_nao_traz_nenhum_numero():
    comparacao = comparar(entrada(*REGRESSAO, total=101))
    dados = lido(comparacao, replace(CABECALHO, faltam_conversas=1))
    assert (dados["veredito"], dados["codigo"]) == ("inconclusivo", 2)
    assert dados["motivos"] == ["incompleta"]
    assert dados["faltam_conversas"] == 1
    for campo in (
        "cenarios",
        "fora",
        "diferenca",
        "contando_perdidas",
        "faltam",
        "lados",
        "criticas_total",
        "criticas",
        "secundarias",
    ):
        assert dados[campo] is None, campo


def test_json_sem_regra_traz_os_numeros_e_a_regra_nula():
    dados = lido(comparar(entrada(*REGRESSAO, regra=None)))
    assert dados["regra"] is None
    assert (dados["motivos"], dados["codigo"]) == (["sem_regra"], 2)
    assert dados["explicacoes"][0].startswith("Sem regra: ")
    assert dados["diferenca"]["valor"] == -0.2


def test_json_recusa_numero_que_nao_e_finito():
    comparacao = comparar(entrada(*REGRESSAO))
    for ruim in (float("nan"), float("inf")):
        for campo in ("media", "inferior"):
            quebrado = replace(comparacao.principal, **{campo: ruim})
            with pytest.raises(ValueError):
                em_json(CABECALHO, replace(comparacao, principal=quebrado), "BRL")
    custo = replace(comparacao.secundarias[1], a=float("nan"), intervalo=(0.0, 0.0))
    with pytest.raises(ValueError):
        em_json(CABECALHO, replace(comparacao, secundarias=(custo,)), "BRL")


def test_com_cinco_cenarios_a_minima_detectavel_nao_existe():
    dados = lido(comparar(entrada((5, "P", "P"))))
    assert dados["diferenca"]["minima_detectavel"] is None
    assert dados["faltam"] == 45


def test_medida_de_um_cenario_so_nao_mostra_numero_sem_intervalo():
    pedido = lido(comparar(entrada((1, "P", "F"))))["secundarias"][0]
    assert pedido["cenarios"] == 1
    assert (pedido["a"], pedido["b"], pedido["diferenca"], pedido["intervalo"]) == (None,) * 4


def test_custo_muito_pequeno_nao_sai_em_notacao_cientifica():
    custo = {"A": Decimal("0.0000001"), "B": Decimal("0.0000003")}
    medida = lido(comparar(entrada((50, "P", "P"), custo=custo)))["secundarias"][1]
    assert (medida["a"], medida["b"]) == ("0.0000001", "0.0000003")


def test_lista_longa_de_criticas_e_cortada_e_diz_quantas_faltam():
    criticas = [critica(n) for n in range(23)]
    dados = lido(com_criticas(critica(99, impede=False), *criticas))
    assert dados["criticas_total"] == 24
    assert [c["conversa"] for c in dados["criticas"]] == [f"conversa-{n}" for n in range(20)]
    (explicacao,) = dados["explicacoes"]
    assert explicacao.endswith("conversa-18, conversa-19 e mais 3.")
    vinte = lido(com_criticas(*criticas[:20]))
    assert vinte["explicacoes"][0].endswith("conversa-18, conversa-19.")


def test_texto_de_fora_no_json_e_uma_linha_curta_sem_controle_nem_ordem():
    hostil = "a\n::error::x\u202e\x1b[2J ##[add-mask]z ##vso[task.complete] " + "y" * 300
    dados = lido(
        com_criticas(critica(evidencia=hostil, cenario=hostil, criterio=hostil)),
        replace(CABECALHO, agentes={"A": hostil, "B": "\u200b"}),
    )
    (falha,) = dados["criticas"]
    textos = (falha["evidencia"], falha["cenario"], falha["criterio"], dados["agentes"]["A"])
    for texto in textos:
        assert texto.startswith("a ::error::x [2J # #[add-mask]z # #vso[task.complete] yyy")
        assert len(texto) <= 202
        assert texto.isprintable()
    assert dados["agentes"]["B"] == "(vazio)"


def test_demonstracao_diz_que_os_20_pontos_foram_plantados():
    plantado = "crivo.demo.lanchonete_regressao:responder"
    for lado in "AB":
        cabecalho = replace(CABECALHO, agentes=CABECALHO.agentes | {lado: plantado})
        assert lido(comparar(entrada(*REGRESSAO)), cabecalho)["demonstracao"] == AVISO_PLANTADO
    assert "20 pontos de queda foram plantados" in AVISO_PLANTADO
