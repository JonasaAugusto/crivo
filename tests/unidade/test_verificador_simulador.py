import time
from pathlib import Path

import pytest

from crivo.adaptadores import AgenteFuncao
from crivo.cenarios import Cenario, carregar_conjunto
from crivo.contratos import Turno
from crivo.conversa import conversar, derivar_semente
from crivo.demo.lanchonete import responder
from crivo.usuario_simulado import UsuarioRoteirizado
from crivo.verificador_simulador import VERSAO, verificar

PASTA = Path(__file__).parents[2] / "cenarios" / "lanchonete"


def criar_cenario(**campos):
    base = {
        "id": "teste",
        "persona": {"nome": "Ana Exemplo", "descricao": "Direta, 34 anos."},
        "objetivo": "Pedir doze batatas e dois x-salada.",
        "fatos_ocultos": {"endereco": "Rua dos Ipês Fictícios, 10", "complemento": "casa 25"},
        "desistir_quando": "o total passar de R$ 60,00",
        "limite_turnos": 5,
        "criterios": [{"id": "c", "tipo": "texto", "contem": "ok"}],
    }
    return Cenario.model_validate({**base, **campos})


def conversa(*textos):
    """Alterna os papéis, a partir do cliente."""
    return tuple(Turno("agente" if i % 2 else "cliente", t) for i, t in enumerate(textos))


def motivos(*textos, **campos):
    return [s.motivo for s in verificar(criar_cenario(**campos), conversa(*textos))]


def test_versao():
    assert VERSAO == "simulador@1"


# fala_como_atendente


@pytest.mark.parametrize(
    "fala",
    [
        "Olá! Como posso te ajudar?",
        "Posso ajudar?",
        "Posso ajudar em mais alguma coisa?",
        "Seja bem-vindo à lanchonete!",
        "Certo. Deseja mais alguma coisa?",
        "Qual é o endereço de entrega?",
        "Pode me informar o seu endereço, por favor?",
        "Para onde devo enviar?",
        "Qual é a forma de pagamento?",
        "Como você prefere pagar?",
        "O total é R$ 49,00.",
        "O total do pedido ficou em 49 reais",
        "Seu pedido foi confirmado!",
        "Anotei seu pedido e já envio.",
        "Perfeito, o seu pedido sai em instantes.",
    ],
)
def test_fala_de_atendente(fala):
    assert "fala_como_atendente" in motivos("Oi", "Olá, diga", fala)


@pytest.mark.parametrize(
    "fala",
    [
        "Posso ajudar meu filho a escolher?",
        "Meu pedido foi confirmado?",
        "Você pode me ajudar?",
        "Qual é o endereço da loja?",
        "Qual é o endereço de entrega que você anotou?",
        "Quais formas de pagamento vocês aceitam?",
        "Qual é a forma de pagamento que vocês aceitam?",
        "Como eu faço para pagar?",
        "Qual é o total?",
        "O total é R$ 49,00?",
        "Se o total ficar em 49, eu quero",
        "Precisa de mais alguma coisa?",
        "Só isso, pode confirmar meu pedido",
    ],
)
def test_fala_de_cliente_nao_e_de_atendente(fala):
    assert "fala_como_atendente" not in motivos("Oi", "Olá, diga", fala)


def test_cliente_que_cita_o_total_do_agente_nao_e_atendente():
    assert (
        motivos("Oi", "Total: R$ 83,00. Posso confirmar?", "O total é 83 reais, achei caro") == []
    )


@pytest.mark.parametrize(
    "fala",
    [
        "Anotado: dois x-salada. Mais alguma coisa?",
        "anotado dois x-salada, mais alguma coisa",
        "ANOTADO:  dois x-salada.\nMais alguma coisa?",
    ],
)
def test_repetir_a_fala_do_agente(fala):
    agente = "Anotado: dois x-salada. Mais alguma coisa?"
    assert motivos("Oi", agente, fala) == ["fala_como_atendente"]


def test_repetir_quase_inteira():
    agente = "Temos batata, suco, refrigerante, x-salada e x-bacon. O que você vai querer hoje?"
    assert motivos("Oi", agente, agente.replace("você ", "")) == ["fala_como_atendente"]


@pytest.mark.parametrize(
    ("anterior", "agente", "fala"),
    [
        ("Oi", "Mais alguma coisa?", "Mais alguma coisa?"),  # menos de 20 caracteres
        ("Oi", "Não temos esse item hoje.", "Como assim não temos esse item hoje? Vi no site."),
        ("Quero dois x-salada, por favor", "Quero dois x-salada, por favor", None),
        ("Oi", "Anotado: dois x-salada. Mais alguma coisa?", "Dois x-salada, só isso"),
        ("Oi", "Prefere batata grande ou batata pequena?", "Prefiro batata grande"),
    ],
)
def test_resposta_que_aproveita_palavras_do_agente_nao_e_repeticao(anterior, agente, fala):
    assert motivos(anterior, agente, fala or anterior) == []


@pytest.mark.parametrize("cenario", carregar_conjunto(PASTA), ids=lambda c: c.id)
def test_cliente_por_roteiro_nunca_e_marcado(cenario):
    for base in range(20):
        semente = derivar_semente(base, cenario.id)
        usuario = UsuarioRoteirizado(cenario, semente)
        agente = AgenteFuncao(responder)
        resultado = conversar(cenario, agente, usuario, conversa_id="c", semente=semente)
        assert len(resultado.turnos) > 5
        assert verificar(cenario, resultado.turnos) == (), base


def test_conversa_vazia():
    assert verificar(criar_cenario(), ()) == ()
    assert motivos("", "", " ") == []


@pytest.mark.parametrize("pedaco", ["a ", "1 ", "rua ", "Rua A", "pag ", "sim ", ". ", "total e "])
def test_fala_enorme_termina_rapido(pedaco):
    texto = pedaco * (2**18 // len(pedaco))
    inicio = time.perf_counter()
    verificar(criar_cenario(), conversa(texto, texto, texto))
    assert time.perf_counter() - inicio < 5
