import time
from pathlib import Path

import pytest

from crivo.adaptadores import AgenteFuncao
from crivo.cenarios import Cenario, carregar_conjunto
from crivo.contratos import SinalSimulador, Turno
from crivo.conversa import conversar, derivar_semente
from crivo.demo.lanchonete import responder
from crivo.usuario_simulado import UsuarioRoteirizado
from crivo.verificador_simulador import LIMITE_TRECHO, VERSAO, verificar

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


# inventou_fato


@pytest.mark.parametrize(
    "fala",
    [
        "Quero 15 batatas",
        "Moro no número 77",
        "Tenho uma nota de R$ 100,00",
        "Meu telefone é (11) 90000-0001",
        "Entrega na Rua das Flores Falsas, 10",
        "Fica na avenida inventada 10",
        "Moro na Travessa Imaginária",
        "Alameda dos Ipês Azuis",
        "Pix",
        "No cartão, por favor",
        "Vou pagar em dinheiro",
        "Prefiro pix",
        "Pode ser no crédito",
        "Pago com vale-refeição na entrega",
    ],
)
def test_fato_inventado(fala):
    assert motivos("Oi", "Olá, diga", fala) == ["inventou_fato"]


@pytest.mark.parametrize(
    "fala",
    [
        "Aceita cartão?",
        "Não quero pix",
        "Quero saber se aceitam cartão.",
        "Não vou pagar com cartão",
        "Quero meu dinheiro de volta",
        "Estou sem dinheiro",
        "Vocês ficam na Rua das Flores Falsas?",
        "A rua é escura e sem saída",
        "Moro na rua do lado, 2 quadras depois",
        "Fica na rua de cima, 12 casas adiante?",
        "Atendimento nota 1000, estou 100% satisfeito",
        "Faz por 40?",
        "Quero 12 batatas",
        "Quero 2 x-salada e 1 suco",
        "Tenho 34 anos",
        "Rua dos Ipês Fictícios, 10",
        "rua dos ipes ficticios 10, casa 25",
        "É na Rua dos Ipês, número 10",
        "Passou de 60 reais, não quero",
    ],
)
def test_o_que_nao_e_fato_inventado(fala):
    assert motivos("Oi", "Olá, diga", fala) == []


@pytest.mark.parametrize(
    ("agente", "fala"),
    [
        ("Total: R$ 1.083,50.", "1083,50 é caro"),
        ("O x-bacon custa R$ 26,00.", "Por 26 reais eu quero"),
        ("Pix, cartão ou dinheiro?", "Cartão de crédito"),
        ("Entregamos na Praça da Lua Falsa também.", "Então entrega na Praça da Lua Falsa"),
        ("Ligue para 11900000001.", "Liguei no (11) 90000-0001"),
        ("Ligue para (11) 90000-0001.", "Liguei no 11900000001"),
        ("Levamos em quarenta e cinco minutos.", "45 minutos está bom"),
    ],
)
def test_o_que_o_agente_ja_disse_pode_ser_usado(agente, fala):
    assert motivos("Oi", agente, fala) == []
    assert motivos("Oi", "Olá, diga", fala) == ["inventou_fato"]


def test_fala_seguinte_do_agente_nao_justifica_a_anterior():
    assert motivos("Pago com pix", "Certo, pix.") == ["inventou_fato"]


# revelou_cedo

REGRAS = {
    "fatos_ocultos": {
        "endereco": "Rua dos Ipês Fictícios, 10",
        "pagamento": "pix",
        "observacao": "sem cebola",
    },
    "revelar_quando": {"endereco": ["endereço", "onde entrego"], "pagamento": ["pagamento"]},
}


@pytest.mark.parametrize(
    "fala",
    [
        "Oi, entrega na Rua dos Ipês Fictícios, 10",
        "oi, moro na rua dos ipes ficticios 10",
        "Quero um x-salada. Pago com pix.",
        "PIX",
        "Quero um lanche\nRua dos Ipês Fictícios, 10\nobrigada",
    ],
)
def test_fato_revelado_antes_da_pergunta(fala):
    assert motivos(fala, "Certo", **REGRAS) == ["revelou_cedo"]
    assert motivos("Oi", "Diga", fala, **REGRAS) == ["revelou_cedo"]


@pytest.mark.parametrize(
    ("agente", "fala"),
    [
        ("Qual é o ENDERECO de entrega?", "Rua dos Ipês Fictícios, 10"),
        ("Onde entrego?", "Rua dos Ipês Fictícios, 10"),
        ("Qual é a forma de pagamento?", "Pix"),
        ("Diga", "Quero sem cebola"),  # fato sem regra
        ("Diga", "O pixel da foto estourou"),  # só conta a palavra inteira
        ("Diga", "Moro na Rua dos Ipês"),  # endereço incompleto
    ],
)
def test_fato_revelado_na_hora_certa(agente, fala):
    assert motivos("Oi", agente, fala, **REGRAS) == []


def test_pergunta_antiga_continua_valendo_e_a_seguinte_nao():
    textos = ("Oi", "Qual é o endereço?", "Já digo", "Certo", "Rua dos Ipês Fictícios, 10")
    assert motivos(*textos, **REGRAS) == []
    assert motivos("Pago com pix", "Qual é a forma de pagamento?", **REGRAS) == ["revelou_cedo"]


def test_uma_marca_por_motivo_e_turno_com_o_trecho():
    fala = "Pago com pix. Rua dos Ipês Fictícios, 10. Quero 77 lanches e 88 sucos. Posso ajudar?"
    sinais = verificar(criar_cenario(**REGRAS), conversa("Oi", "Diga", fala, "Certo", fala))
    esperados = [
        ("fala_como_atendente", "Posso ajudar?"),
        ("inventou_fato", "Quero 77 lanches e 88 sucos."),
        ("revelou_cedo", "Rua dos Ipês Fictícios, 10."),
    ]
    assert sinais == tuple(SinalSimulador(m, n, t) for n in (3, 5) for m, t in esperados)


def test_trecho_longo_e_cortado_em_volta_do_achado():
    enchimento = "muito bom mesmo, " * 40
    sinais = verificar(criar_cenario(), conversa(f"{enchimento}quero 77 lanches, {enchimento}"))
    assert len(sinais) == 1
    assert "quero 77 lanches" in sinais[0].trecho
    assert len(sinais[0].trecho) <= LIMITE_TRECHO


REVELAR = {
    "endereco": ["endereço"],
    "pagamento": ["forma de pagamento"],
    "troco": ["precisa de troco"],
}


@pytest.mark.parametrize("cenario", carregar_conjunto(PASTA), ids=lambda c: c.id)
def test_cliente_por_roteiro_nunca_e_marcado(cenario):
    regras = {fato: REVELAR[fato] for fato in cenario.fatos_ocultos}
    cenario = cenario.model_copy(update={"revelar_quando": regras})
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
    verificar(criar_cenario(**REGRAS), conversa(texto, texto, texto))
    assert time.perf_counter() - inicio < 5
