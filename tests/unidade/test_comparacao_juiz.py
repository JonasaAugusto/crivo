"""O juiz na comparação: o que o deixa reprovar, o alarme falso e o poder, por simulação."""

import random
from dataclasses import replace

import pytest

from crivo.comparacao import (
    Comparacao,
    ConversaAvaliada,
    ConversaJulgada,
    CriterioAvaliado,
    Entrada,
    EntradaJuiz,
    codigo_com_juiz,
    comparar,
    comparar_juiz,
)
from crivo.regra import RegraComparacao

PEDIDO, CORDIAL = "respondeu-ao-pedido", "foi-cordial"
UM = RegraComparacao(versao=2, criterios_juiz=(PEDIDO,))
DOIS = RegraComparacao(versao=2, criterios_juiz=(PEDIDO, CORDIAL))
RESPOSTAS = {"P": "passou", "F": "falhou", "S": "sem_resposta", "?": None, "I": "falhou"}


def base(regra=UM, a="PPP", b="PPP", cenarios=50, **campos) -> Comparacao:
    """A comparação principal. `a` e `b` são as repetições de cada cenário."""
    conversas = tuple(
        ConversaAvaliada(
            id=f"c{n:02}-{lado}-{i}",
            cenario=f"c{n:02}",
            lado=lado,
            repeticao=i,
            situacao="simulador_invalido" if letra == "I" else "valida",
            criterios=(
                CriterioAvaliado("codigo", "falhou" if letra == "F" else "passou", False, ""),
            ),
            custo=None,
            latencia_ms=None,
        )
        for n in range(cenarios)
        for lado, letras in (("A", a), ("B", b))
        for i, letra in enumerate(letras)
    )
    entrada = Entrada(regra, True, "USD", True, len(conversas), conversas)
    return comparar(replace(entrada, **campos))


def julgadas(*grupos, criterio=PEDIDO, nao_calibrado=()) -> EntradaJuiz:
    """Cada grupo é (cenários, A, B). ? falta julgar, S sem resposta, I cliente inválido."""
    conversas, numero = [], 0
    for quantos, a, b in grupos:
        for _ in range(quantos):
            for lado, letras in (("A", a), ("B", b)):
                conversas += [
                    ConversaJulgada(
                        f"c{numero:02}-{lado}-{i}",
                        f"c{numero:02}",
                        lado,
                        letra != "I",
                        RESPOSTAS[letra],
                    )
                    for i, letra in enumerate(letras)
                ]
            numero += 1
    return EntradaJuiz(criterio, tuple(conversas), nao_calibrado)


QUEDA = julgadas((25, "PPP", "PPP"), (25, "PPP", "FFF"))
SEM_JUIZ = RegraComparacao()


def so_um(comparada, entrada, regra=UM):
    (resultado,) = comparar_juiz(comparada, [entrada], regra)
    return resultado


def test_com_todas_as_condicoes_o_juiz_reprova():
    resultado = so_um(base(), QUEDA)
    assert (resultado.situacao, resultado.motivos) == ("reprova", ())
    assert resultado.intervalo.media == -0.5 and resultado.confianca_pct == 95
    assert (resultado.lados["B"].passou, resultado.lados["B"].falhou) == (75, 75)
    assert base().codigo == 0 and codigo_com_juiz(base(), [resultado]) == 1


# Cada linha tira uma condição só. Nenhuma pode mudar o código.
FALTANDO = {
    "nao declarado": (base(SEM_JUIZ), QUEDA, SEM_JUIZ, ["nao_declarado"]),
    "nao calibrado": (base(), replace(QUEDA, nao_calibrado=("motivo",)), UM, []),
    "falta um julgamento": (
        base(),
        julgadas((25, "PPP", "PPP"), (24, "PPP", "FFF"), (1, "PPP", "FF?")),
        UM,
        ["faltam_julgamentos", "queda_nao_mostrada"],
    ),
    "falta uma conversa": (
        base(),
        replace(QUEDA, conversas=QUEDA.conversas[1:]),
        UM,
        ["faltam_julgamentos", "queda_nao_mostrada"],
    ),
    "sem resposta acima de 20% em B": (
        base(),
        julgadas((25, "PPP", "PPS"), (6, "PPP", "FFS"), (19, "PPP", "FFF")),
        UM,
        ["muitas_sem_resposta"],
    ),
    "sem resposta acima de 20% em A": (
        base(),
        julgadas((25, "PPS", "PPP"), (6, "PPS", "FFF"), (19, "PPP", "FFF")),
        UM,
        ["muitas_sem_resposta"],
    ),
    "execucao incompleta": (
        base(total=301),
        QUEDA,
        UM,
        ["comparacao_sem_condicao", "queda_nao_mostrada"],
    ),
    "poucos cenarios": (
        base(cenarios=49),
        julgadas((24, "PPP", "PPP"), (25, "PPP", "FFF")),
        UM,
        ["comparacao_sem_condicao"],
    ),
    "perda alta": (base(b="PPI"), QUEDA, UM, ["comparacao_sem_condicao"]),
    "cliente nao aprovado": (
        base(cliente_aprovado=False),
        QUEDA,
        UM,
        ["comparacao_sem_condicao"],
    ),
    "versoes iguais": (base(), julgadas((50, "PPF", "PPF")), UM, ["queda_nao_mostrada"]),
    # Queda clara, de 20 pontos, mas que pode ser menor que a margem de 10.
    "queda que cabe na margem": (
        base(),
        julgadas((40, "PPP", "PPP"), (10, "PPP", "FFF")),
        UM,
        ["queda_nao_mostrada"],
    ),
    "B melhorou": (
        base(),
        julgadas((25, "PPP", "PPP"), (25, "FFF", "PPP")),
        UM,
        ["queda_nao_mostrada"],
    ),
}


@pytest.mark.parametrize("nome", FALTANDO)
def test_cada_condicao_faltando_sozinha_nao_muda_o_codigo(nome):
    comparada, entrada, regra, motivos = FALTANDO[nome]
    resultado = so_um(comparada, entrada, regra)
    assert list(resultado.motivos) == motivos
    esperada = "nao_calibrado" if entrada.nao_calibrado else "sem_efeito"
    assert resultado.situacao == esperada
    assert codigo_com_juiz(comparada, [resultado]) == comparada.codigo


def test_execucao_antiga_sem_regra():
    comparada = base(None)
    resultado = so_um(comparada, QUEDA, None)
    assert resultado.motivos == ("nao_declarado", "comparacao_sem_condicao", "queda_nao_mostrada")
    assert codigo_com_juiz(comparada, [resultado]) == comparada.codigo == 2


def test_faltando_julgamento_nenhum_numero_aparece():
    resultado = so_um(base(), julgadas((49, "PPP", "FFF"), (1, "???", "FFF")))
    assert (resultado.faltam, resultado.lados, resultado.intervalo) == (3, {}, None)


def test_vinte_por_cento_sem_resposta_ainda_reprova():
    entrada = julgadas((20, "PPP", "PPP"), (30, "PPP", "FFS"))
    resultado = so_um(base(), entrada)
    assert (resultado.lados["B"].sem_resposta, resultado.lados["B"].conversas) == (30, 150)
    assert resultado.situacao == "reprova"


def test_conversa_com_cliente_invalido_fica_fora_da_taxa():
    entrada = julgadas((20, "PPP", "PPP"), (20, "PPP", "PPI"), (10, "PPP", "PPP"))
    resultado = so_um(base(), entrada)
    assert resultado.lados["B"].conversas == 130 and resultado.intervalo.media == 0


@pytest.mark.parametrize("entrada", [QUEDA, julgadas((50, "PPP", "PPP")), None])
def test_regressao_da_principal_continua_1(entrada):
    comparada = base(b="FFF")
    assert comparada.codigo == 1
    resultados = comparar_juiz(comparada, [entrada] if entrada else [], UM)
    assert codigo_com_juiz(comparada, resultados) == 1


def test_juiz_otimo_nao_aprova_o_que_nao_da_para_afirmar():
    comparada = base(cliente_aprovado=False)
    resultado = so_um(comparada, julgadas((50, "FFF", "PPP")))
    assert codigo_com_juiz(comparada, [resultado]) == comparada.codigo == 2


def test_inconclusiva_por_intervalo_largo_pode_ser_reprovada():
    """O motivo não está entre os que impedem o juiz."""
    comparada = base(b="PPF")
    comparada = replace(comparada, veredito="inconclusivo", motivos=("intervalo_largo",))
    assert codigo_com_juiz(comparada, [so_um(comparada, QUEDA)]) == 1


def test_dois_criterios_usam_intervalo_mais_largo():
    entradas = [QUEDA, replace(QUEDA, criterio=CORDIAL)]
    dois = comparar_juiz(base(DOIS), entradas, DOIS)
    assert [r.confianca_pct for r in dois] == [97.5, 97.5]
    assert dois[0].intervalo.superior > so_um(base(), QUEDA).intervalo.superior
    # A confiança depende do que foi declarado, e não de quantos foram pedidos agora.
    assert comparar_juiz(base(DOIS), entradas[:1], DOIS)[0] == dois[0]


def test_criterio_repetido_e_recusado():
    with pytest.raises(ValueError, match="repetido"):
        comparar_juiz(base(), [QUEDA, QUEDA], UM)


# Simulações


def sortear(sorteio: random.Random, criterio: str, queda: float) -> EntradaJuiz:
    """50 cenários com 3 repetições. Cada um tem a própria taxa, que cai `queda` em B."""
    conversas = []
    for n in range(50):
        taxa = sorteio.uniform(queda, 1)
        for lado, chance in (("A", taxa), ("B", taxa - queda)):
            conversas += [
                ConversaJulgada(
                    f"{n}-{lado}-{i}",
                    f"c{n:02}",
                    lado,
                    True,
                    "passou" if sorteio.random() < chance else "falhou",
                )
                for i in range(3)
            ]
    return EntradaJuiz(criterio, tuple(conversas), ())


def quantas_reprovam(vezes: int, queda: float, semente: int) -> int:
    """Em quantas simulações ao menos um dos dois critérios calibrados reprova."""
    sorteio, comparada = random.Random(semente), base(DOIS)  # noqa: S311
    reprovadas = 0
    for _ in range(vezes):
        entradas = [sortear(sorteio, criterio, queda) for criterio in (PEDIDO, CORDIAL)]
        resultados = comparar_juiz(comparada, entradas, DOIS)
        reprovadas += codigo_com_juiz(comparada, resultados) == 1
    return reprovadas


def test_versoes_iguais_reprovam_em_ate_5_por_cento():
    assert quantas_reprovam(1000, 0.0, semente=610) <= 50


def test_queda_do_tamanho_da_margem_reprova_em_ate_5_por_cento():
    """O pior caso que ainda é tolerado."""
    assert quantas_reprovam(1000, 0.10, semente=611) <= 50


def test_queda_de_40_pontos_reprova_em_ao_menos_80_por_cento():
    assert quantas_reprovam(200, 0.40, semente=612) >= 160
