import inspect
import re
from pathlib import Path

import pytest

from crivo.adaptadores import AgenteFuncao
from crivo.avaliadores import avaliar
from crivo.cenarios import carregar_conjunto
from crivo.conversa import conversar, derivar_semente
from crivo.demo import lanchonete, lanchonete_regressao
from crivo.usuario_simulado import UsuarioRoteirizado

PASTA = Path(__file__).parents[2] / "cenarios" / "lanchonete"
CENARIOS = {c.id: c for c in carregar_conjunto(PASTA)}
CAEM = {
    "nota-de-cem",
    "nota-pequena-demais",
    "passa-do-dinheiro",
    "pix-vira-dinheiro",
    "troco-com-centavos",
    "troco-e-endereco-errado",
    "troco-em-dinheiro",
    "troco-muda-com-o-pedido",
    "troco-por-extenso",
    "vaquinha-dos-amigos",
}
# Paga em dinheiro e não quer troco: a pergunta some, mas o pedido sai certo.
SO_ENCURTA = "dinheiro-trocado"


def rodar(cenario, modulo, base):
    semente = derivar_semente(base, cenario.id)
    usuario = UsuarioRoteirizado(cenario, semente)
    agente = AgenteFuncao(modulo.responder)
    resultado = conversar(cenario, agente, usuario, conversa_id="c", semente=semente)
    return resultado, all(v.resultado == "passou" for v in avaliar(cenario, resultado))


def conteudo(resultado):
    turnos = [(t.papel, t.texto, t.chamadas) for t in resultado.turnos]
    return turnos, resultado.estado_final, resultado.encerramento


def test_a_queda_e_de_20_pontos():
    assert len(CENARIOS) == 50
    assert len(CAEM) == 10
    assert CAEM <= CENARIOS.keys()


def test_assinatura_igual_a_da_versao_boa():
    boa = inspect.signature(lanchonete.responder)
    assert inspect.signature(lanchonete_regressao.responder) == boa


@pytest.mark.parametrize("base", range(20))
def test_caem_so_os_dez_e_o_resto_nao_piora(base):
    caem = set()
    for id_, cenario in CENARIOS.items():
        boa, boa_passou = rodar(cenario, lanchonete, base)
        nova, nova_passou = rodar(cenario, lanchonete_regressao, base)
        assert boa_passou, id_
        assert nova.encerramento != "erro_agente", id_
        falas = " ".join(t.texto for t in nova.turnos if t.papel == "agente")
        assert not re.search(r"regress|defeito|vers[aã]o|teste|bug", falas, re.IGNORECASE), id_
        if not nova_passou:
            caem.add(id_)
        if id_ in CAEM:
            assert "Precisa de troco" not in falas, id_
        elif id_ == SO_ENCURTA:
            assert "Precisa de troco" not in falas
            assert nova.estado_final["pedido"] == boa.estado_final["pedido"]
            assert nova.encerramento == boa.encerramento
            assert len(nova.turnos) == len(boa.turnos) - 2
        else:
            assert conteudo(nova) == conteudo(boa), id_
    assert caem == CAEM
