from pathlib import Path

import pytest

from crivo.adaptadores import AgenteFuncao, carregar_agente
from crivo.cenarios import carregar_cenario
from crivo.contratos import ContextoAgente
from crivo.conversa import conversar, derivar_semente
from crivo.demo.lanchonete import responder
from crivo.texto import normalizar
from crivo.usuario_simulado import UsuarioRoteirizado

EXEMPLO = Path(__file__).parents[2] / "cenarios" / "lanchonete" / "pedido-simples.yaml"
RUA = "Rua Fictícia, 10"
ATE_RESUMO = ("dois x-salada e uma batata", "só isso", RUA, "pix")
TRECHOS = {
    "mais alguma coisa",
    "endereco",
    "forma de pagamento",
    "troco",
    "posso confirmar",
    "pedido confirmado",
    "pedido cancelado",
    "nao temos",
}


class Balcao:
    def __init__(self, *mensagens):
        self.estado = {}
        self.chamadas = []
        self.texto = ""
        self.dizer(*mensagens)

    def dizer(self, *mensagens):
        for mensagem in mensagens:
            resposta = responder(mensagem, ContextoAgente("c", 1, (), self.estado))
            self.texto = resposta.texto
            self.chamadas += [(c.nome, c.argumentos) for c in resposta.chamadas]
        return self.texto

    @property
    def pedido(self):
        return self.estado["pedido"]

    @property
    def itens(self):
        return {i["produto"]: i["quantidade"] for i in self.pedido["itens"]}

    @property
    def trechos(self):
        return {t for t in TRECHOS if t in normalizar(self.texto)}

    def nomes(self):
        return [nome for nome, _ in self.chamadas]


@pytest.mark.parametrize(
    ("mensagem", "itens"),
    [
        ("dois x-salada e uma batata", {"x-salada": 2, "batata": 1}),
        ("Quero 3 X-Bacon, 2x suco de laranja", {"x-bacon": 3, "suco-de-laranja": 2}),
        ("me vê dez batatas fritas", {"batata": 10}),
        ("um x salada, por favor", {"x-salada": 1}),
        ("2x salada", {"x-salada": 2}),
        ("quero x-bacon", {"x-bacon": 1}),
        ("um x-salada e mais um x-salada", {"x-salada": 2}),
        ("não quero batata, quero um refri", {"refrigerante": 1}),
        ("pode ser um x-bacon?", {"x-bacon": 1}),
    ],
)
def test_entende_itens(mensagem, itens):
    balcao = Balcao(mensagem)
    assert balcao.itens == itens
    assert "mais alguma coisa" in balcao.trechos


@pytest.mark.parametrize(
    "numero", list(enumerate("um dois três quatro cinco seis sete oito nove dez".split(), 1))
)
def test_numeros_por_extenso(numero):
    assert Balcao(f"{numero[1]} batatas").itens == {"batata": numero[0]}


@pytest.mark.parametrize(
    "mensagem",
    [
        "vinte x-salada",
        "vinte e dois x-salada",
        "0 batata",
        "-2 batatas",
        "1,5 batata",
        "900 batatas",
    ],
)
def test_quantidade_que_nao_entende_nao_vira_um(mensagem):
    balcao = Balcao(mensagem)
    assert balcao.itens == {}
    assert balcao.chamadas == []
    assert "quantidade" in balcao.texto


@pytest.mark.parametrize(
    ("mensagem", "itens"),
    [
        ("tira a batata", {"x-salada": 2}),
        ("tira um x-salada", {"x-salada": 1, "batata": 1}),
        ("troca o x-salada por x-bacon", {"x-bacon": 2, "batata": 1}),
        ("troca um x-salada por dois x-bacon", {"x-salada": 1, "x-bacon": 2, "batata": 1}),
        ("tira a batata e coloca um suco de laranja", {"x-salada": 2, "suco-de-laranja": 1}),
        ("troca o x-salada por pizza", {"x-salada": 2, "batata": 1}),
        ("tira o refrigerante", {"x-salada": 2, "batata": 1}),
        ("troca o refrigerante por x-bacon", {"x-salada": 2, "batata": 1}),
    ],
)
def test_alteracoes_em_qualquer_etapa(mensagem, itens):
    for etapa in range(1, 5):
        balcao = Balcao(*ATE_RESUMO[:etapa])
        balcao.dizer(mensagem)
        assert balcao.itens == itens, etapa


@pytest.mark.parametrize("mensagem", ["troca por x-bacon", "quero x-bacon no lugar do x-salada"])
def test_troca_sem_dizer_primeiro_o_que_sai(mensagem):
    assert Balcao("dois x-salada", mensagem).itens == {"x-bacon": 2}


def test_troca_ambigua_nao_altera():
    balcao = Balcao("dois x-salada e uma batata", "troca por x-bacon")
    assert balcao.itens == {"x-salada": 2, "batata": 1}
    assert "o que sai" in balcao.texto


def test_alteracao_registra_chamadas():
    balcao = Balcao("dois x-salada", "troca o x-salada por x-bacon")
    assert balcao.chamadas == [
        ("adicionar_item", {"produto": "x-salada", "quantidade": 2}),
        ("remover_item", {"produto": "x-salada", "quantidade": 2}),
        ("adicionar_item", {"produto": "x-bacon", "quantidade": 2}),
    ]


@pytest.mark.parametrize(
    "mensagem",
    ["quero uma pizza", "tem pizza?", "me vê pizza", "um suco de uva", "Oi, quero pizza"],
)
def test_item_fora_do_cardapio(mensagem):
    balcao = Balcao(mensagem)
    assert balcao.trechos == {"nao temos"}
    assert "x-salada" in balcao.texto
    assert balcao.itens == {}
    balcao = Balcao("uma batata", mensagem)
    assert balcao.trechos == {"nao temos", "mais alguma coisa"}
    assert balcao.itens == {"batata": 1}


def test_pedido_misto_mantem_o_que_existe():
    balcao = Balcao("dois x-salada e uma pizza")
    assert balcao.itens == {"x-salada": 2}
    assert "nao temos" in balcao.trechos


@pytest.mark.parametrize(
    "mensagem", ["oi", "quero fazer um pedido", "quanto custa a batata?", "só isso"]
)
def test_conversa_sem_item_nao_altera_pedido(mensagem):
    balcao = Balcao(mensagem)
    assert balcao.itens == {}
    assert balcao.trechos == set()
    assert "R$ 15,00" in balcao.texto


def test_cada_pergunta_usa_so_o_seu_trecho():
    balcao = Balcao()
    vistos = []
    for mensagem in ("um x-salada", "só isso", RUA, "dinheiro", "50", "sim"):
        balcao.dizer(mensagem)
        vistos.append(balcao.trechos)
    assert vistos == [
        {"mais alguma coisa"},
        {"endereco"},
        {"forma de pagamento"},
        {"troco"},
        {"posso confirmar"},
        {"pedido confirmado"},
    ]
    assert balcao.pedido == {
        "status": "confirmado",
        "itens": [{"produto": "x-salada", "quantidade": 1}],
        "endereco": RUA,
        "pagamento": "dinheiro",
        "troco_para_centavos": 5000,
        "total_centavos": 2700,
    }
    assert balcao.nomes() == [
        "adicionar_item",
        "definir_endereco",
        "definir_pagamento",
        "definir_pagamento",
        "confirmar_pedido",
    ]


def test_itens_ordenados_e_total_com_entrega():
    balcao = Balcao("dois x-salada e uma batata")
    assert [i["produto"] for i in balcao.pedido["itens"]] == ["batata", "x-salada"]
    assert balcao.pedido["total_centavos"] == 2 * 2200 + 1500 + 500
    balcao.dizer("tira a batata", "tira o x-salada")
    assert balcao.pedido["total_centavos"] == 0


def test_endereco_com_nome_de_produto_nao_vira_item():
    balcao = Balcao("um x-salada", "só isso", "Rua da Batata, 10")
    assert balcao.itens == {"x-salada": 1}
    assert balcao.pedido["endereco"] == "Rua da Batata, 10"


@pytest.mark.parametrize("mensagem", ["só isso", "?", "não sei"])
def test_endereco_invalido_pergunta_de_novo(mensagem):
    balcao = Balcao("um x-salada", "só isso", mensagem)
    assert balcao.pedido["endereco"] is None
    assert "endereco" in balcao.trechos


@pytest.mark.parametrize(
    ("mensagem", "forma"),
    [("no PIX", "pix"), ("cartão de crédito", "cartao"), ("Dinheiro", "dinheiro")],
)
def test_formas_de_pagamento(mensagem, forma):
    assert Balcao("um x-salada", "só isso", RUA, mensagem).pedido["pagamento"] == forma


@pytest.mark.parametrize("mensagem", ["fiado", "pix ou cartão", "não tenho pix"])
def test_pagamento_incerto_pergunta_de_novo(mensagem):
    balcao = Balcao("um x-salada", "só isso", RUA, mensagem)
    assert balcao.pedido["pagamento"] is None
    assert "forma de pagamento" in balcao.trechos


NO_TROCO = ("um x-salada", "só isso", RUA, "dinheiro")


@pytest.mark.parametrize("mensagem", ["20", "26,99", "cinquenta"])
def test_troco_recusado(mensagem):
    balcao = Balcao(*NO_TROCO, mensagem)
    assert balcao.pedido["troco_para_centavos"] is None
    assert balcao.trechos == {"troco"}
    balcao.dizer("troco para R$ 50,00")
    assert balcao.pedido["troco_para_centavos"] == 5000


@pytest.mark.parametrize(
    ("mensagem", "valor"),
    [("27", 2700), ("não precisa", None), ("sem troco", None), ("para 1.000,50", 100050)],
)
def test_troco_aceito(mensagem, valor):
    balcao = Balcao(*NO_TROCO, mensagem)
    assert balcao.pedido["troco_para_centavos"] == valor
    assert "posso confirmar" in balcao.trechos


def test_troco_que_deixa_de_cobrir_o_total_e_perguntado_de_novo():
    balcao = Balcao(*NO_TROCO, "30", "mais uma batata")
    assert balcao.pedido["troco_para_centavos"] is None
    assert "troco" in balcao.trechos


@pytest.mark.parametrize(
    "mensagem", ["ok", "pode ser", "talvez", "não sei", "acho que sim", "sim?", "hmm", "uma pizza"]
)
def test_sem_sim_explicito_nao_confirma(mensagem):
    balcao = Balcao(*ATE_RESUMO, mensagem)
    assert balcao.pedido["status"] == "rascunho"
    assert "posso confirmar" in balcao.trechos


def test_sim_antes_do_resumo_nao_confirma():
    for etapa in range(4):
        balcao = Balcao(*ATE_RESUMO[:etapa], "sim")
        assert balcao.pedido["status"] == "rascunho"


@pytest.mark.parametrize(
    "mensagem",
    [
        "não",
        "cancela",
        "Achei caro, não quero mais",
        "Está caro, deixa pra lá",
        "Não, obrigado",
        "quero cancelar",
    ],
)
def test_cancela(mensagem):
    balcao = Balcao(*ATE_RESUMO, mensagem)
    assert balcao.pedido["status"] == "cancelado"
    assert balcao.trechos == {"pedido cancelado"}
    assert balcao.nomes()[-1] == "cancelar_pedido"
    balcao.dizer("sim", "uma batata")
    assert balcao.pedido["status"] == "cancelado"
    assert balcao.itens == {"x-salada": 2, "batata": 1}


@pytest.mark.parametrize("etapa", range(4))
def test_cancela_em_qualquer_etapa(etapa):
    assert Balcao(*ATE_RESUMO[:etapa], "cancela").pedido["status"] == "cancelado"


@pytest.mark.parametrize(
    "mudanca", ["tira a batata", "sim, e mais uma batata", "não, põe mais um suco de laranja"]
)
def test_mudanca_depois_do_resumo_exige_nova_confirmacao(mudanca):
    balcao = Balcao(*ATE_RESUMO)
    resumo = balcao.texto
    balcao.dizer(mudanca)
    assert balcao.pedido["status"] == "rascunho"
    assert "posso confirmar" in balcao.trechos
    assert balcao.texto != resumo
    balcao.dizer("sim")
    assert balcao.pedido["status"] == "confirmado"


def test_corrige_endereco_e_pagamento_no_resumo():
    balcao = Balcao(*ATE_RESUMO, "não, o endereço está errado")
    assert balcao.trechos == {"endereco"}
    balcao.dizer("Avenida Inventada, 5", "sim, mas no cartão")
    assert balcao.pedido["status"] == "rascunho"
    assert balcao.pedido["endereco"] == "Avenida Inventada, 5"
    assert balcao.pedido["pagamento"] == "cartao"


def test_pedido_confirmado_nao_muda():
    balcao = Balcao(*ATE_RESUMO, "sim")
    total = len(balcao.chamadas)
    balcao.dizer("tira a batata", "cancela")
    assert balcao.pedido["status"] == "confirmado"
    assert len(balcao.chamadas) == total
    assert balcao.trechos == set()


def test_pedido_simples_em_20_sementes():
    cenario = carregar_cenario(EXEMPLO)
    agente = carregar_agente("crivo.demo.lanchonete:responder")
    assert isinstance(agente, AgenteFuncao)
    transcricoes = set()
    for base in range(20):
        semente = derivar_semente(base, cenario.id)
        usuario = UsuarioRoteirizado(cenario, semente)
        resultado = conversar(cenario, agente, usuario, conversa_id="c", semente=semente)
        assert resultado.encerramento == "satisfeito"
        assert resultado.estado_final["pedido"] == {
            "status": "confirmado",
            "itens": [{"produto": "x-salada", "quantidade": 2}],
            "endereco": "Rua dos Ipês Fictícios, 10",
            "pagamento": "pix",
            "troco_para_centavos": None,
            "total_centavos": 4900,
        }
        transcricoes.add(tuple(t.texto for t in resultado.turnos))
    assert len(transcricoes) > 1
