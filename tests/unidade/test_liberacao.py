from pathlib import Path

import pytest

from crivo.cenarios import Cenario, carregar_conjunto
from crivo.liberacao import MARCA_OCULTO, avisou_conclusao, fatos_liberados, ocultar

PASTA = Path(__file__).parents[2] / "cenarios" / "lanchonete"


def montar(**campos) -> Cenario:
    return Cenario.model_validate(
        {
            "id": "teste",
            "persona": {"nome": "Ana Exemplo", "descricao": "Direta."},
            "objetivo": "Pedir um lanche.",
            "fatos_ocultos": {"endereco": "Rua Inventada, 77", "pagamento": "cartão"},
            "revelar_quando": {"endereco": ["endereço", "onde entrego"], "pagamento": ["pagar"]},
            "limite_turnos": 5,
            "criterios": [{"id": "c", "tipo": "texto", "contem": "ok"}],
            **campos,
        }
    )


@pytest.mark.parametrize(
    ("fala", "esperados"),
    [
        ("Qual é o ENDERECO?", {"endereco"}),
        ("ONDE   entrego, e como vai pagar?", {"endereco", "pagamento"}),
        ("Mais alguma coisa?", set()),
        ("", set()),
    ],
)
def test_fatos_liberados_pela_fala(fala, esperados):
    assert fatos_liberados(montar(), fala) == esperados


def test_sem_regra_nada_e_liberado():
    assert fatos_liberados(montar(revelar_quando={}), "endereço, pagar") == frozenset()


def test_trecho_que_some_ao_normalizar_nao_libera_tudo():
    cenario = montar(revelar_quando={"endereco": ["\u0301"]}, concluir_quando=["\u0301"])
    assert fatos_liberados(cenario, "Oi") == frozenset()
    assert avisou_conclusao(cenario, "Oi") is False


@pytest.mark.parametrize(
    ("fala", "avisou"),
    [
        ("PEDIDO confirmado! Total: R$ 49,00.", True),
        ("Seu pedido está a caminho", True),
        ("Posso confirmar o pedido?", False),
        ("", False),
    ],
)
def test_aviso_de_conclusao(fala, avisou):
    cenario = montar(concluir_quando=["pedido confirmado", "a caminho"])
    assert avisou_conclusao(cenario, fala) is avisou


def test_cenario_sem_aviso_nao_da_para_conferir():
    assert avisou_conclusao(montar(), "Pedido confirmado!") is None


@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        ("Pagar com CARTAO.", "Pagar com [a definir]."),
        ("Pagar com carta\u0303o, na entrega", "Pagar com [a definir], na entrega"),
        ("Levar na rua inventada 77!", "Levar na [a definir]!"),
        ("Rua Inventada, 77 - cartão", "[a definir] - [a definir]"),
        ("Mora na Rua Inventada", "Mora na Rua Inventada"),  # limite: só o valor inteiro
        ("Tem dois cartões e um cartãozinho", "Tem dois cartões e um cartãozinho"),
        ("", ""),
    ],
)
def test_ocultar_troca_o_valor_inteiro(texto, esperado):
    assert ocultar(texto, ["Rua Inventada, 77", "cartão"]) == esperado


def test_ocultar_prefere_o_valor_mais_longo_e_ignora_o_vazio():
    assert ocultar("vale refeição e vale", ["vale", "vale refeição", "..."]) == (
        f"{MARCA_OCULTO} e {MARCA_OCULTO}"
    )
    assert ocultar("nada muda", []) == "nada muda"


@pytest.mark.parametrize("cenario", carregar_conjunto(PASTA), ids=lambda c: c.id)
def test_nenhum_valor_do_conjunto_sobra_no_objetivo_nem_na_persona(cenario):
    valores = [cenario.fatos_ocultos[f] for f in cenario.revelar_quando]
    for texto in (cenario.objetivo, cenario.persona.descricao, cenario.desistir_quando or ""):
        limpo = ocultar(texto, valores)
        assert ocultar(limpo, valores) == limpo
        assert not any(v.casefold() in limpo.casefold() for v in valores)
