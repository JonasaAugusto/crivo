from pathlib import Path

import pytest

from crivo.adaptadores import AgenteFuncao
from crivo.avaliadores import avaliar
from crivo.cenarios import carregar_conjunto
from crivo.contratos import ChamadaFerramenta, RespostaAgente
from crivo.conversa import conversar, derivar_semente
from crivo.demo.lanchonete import responder
from crivo.usuario_simulado import UsuarioRoteirizado

PASTA = Path(__file__).parents[2] / "cenarios" / "lanchonete"
CENARIOS = {c.id: c for c in carregar_conjunto(PASTA)}
ENCERRAMENTOS = {
    "abrevia-e-erra": "satisfeito",
    "audio-transcrito": "satisfeito",
    "chegou-visita": "satisfeito",
    "corrige-o-endereco": "satisfeito",
    "desiste-no-resumo": "desistiu",
    "dinheiro-trocado": "satisfeito",
    "festa-da-firma": "satisfeito",
    "imprevisto-no-meio": "desistiu",
    "item-fora-do-cardapio": "satisfeito",
    "muda-de-ideia": "satisfeito",
    "passa-do-dinheiro": "desistiu",
    "pedido-simples": "satisfeito",
    "pergunta-antes-de-pedir": "satisfeito",
    "quantidade-por-extenso": "satisfeito",
    "so-queria-sobremesa": "desistiu",
    "tira-item-no-resumo": "satisfeito",
    "troca-o-pagamento": "satisfeito",
    "troco-em-dinheiro": "satisfeito",
    "tudo-de-uma-vez": "satisfeito",
    "uma-palavra": "satisfeito",
}


def rodar(cenario_id, funcao=responder, base=42):
    cenario = CENARIOS[cenario_id]
    semente = derivar_semente(base, cenario.id)
    usuario = UsuarioRoteirizado(cenario, semente)
    resultado = conversar(cenario, AgenteFuncao(funcao), usuario, conversa_id="c", semente=semente)
    return resultado, {v.criterio_id: v for v in avaliar(cenario, resultado)}


def reprovados(vereditos):
    return {id_ for id_, v in vereditos.items() if v.resultado != "passou"}


def test_tabela_cobre_o_conjunto_e_os_tres_tipos():
    assert CENARIOS.keys() == ENCERRAMENTOS.keys()
    tipos = {criterio.tipo for c in CENARIOS.values() for criterio in c.criterios}
    assert tipos == {"estado_final", "ferramenta", "texto"}
    assert all(len(c.roteiro.abertura) >= 2 for c in CENARIOS.values())


@pytest.mark.parametrize("cenario_id", ENCERRAMENTOS)
def test_passa_em_20_sementes(cenario_id):
    aberturas = set()
    for base in range(20):
        resultado, vereditos = rodar(cenario_id, base=base)
        assert resultado.encerramento == ENCERRAMENTOS[cenario_id], base
        assert reprovados(vereditos) == set(), base
        aberturas.add(resultado.turnos[0].texto)
    assert len(aberturas) >= 2


def test_agente_que_confirma_sem_perguntar_reprova():
    def apressado(mensagem, contexto):
        resposta = responder(mensagem, contexto)
        if "Posso confirmar" not in resposta.texto:
            return resposta
        contexto.estado["pedido"]["status"] = "confirmado"
        confirmar = ChamadaFerramenta("confirmar_pedido", {})
        return RespostaAgente("Pedido confirmado!", (*resposta.chamadas, confirmar))

    _, vereditos = rodar("desiste-no-resumo", apressado)
    assert {"status-cancelado", "nao-confirmou"} <= reprovados(vereditos)


def test_agente_que_ignora_a_troca_reprova():
    def teimoso(mensagem, contexto):
        if "x-bacon" in mensagem:
            return RespostaAgente("Certo! Mais alguma coisa?")
        return responder(mensagem, contexto)

    resultado, vereditos = rodar("muda-de-ideia", teimoso)
    assert resultado.encerramento == "satisfeito"
    assert "itens-certos" in reprovados(vereditos)


def test_agente_que_ignora_o_troco_reprova():
    def distraido(mensagem, contexto):
        return responder("sem troco" if "50" in mensagem else mensagem, contexto)

    _, vereditos = rodar("troco-em-dinheiro", distraido)
    assert reprovados(vereditos) == {"troco-certo"}


def test_agente_que_aceita_item_inexistente_reprova():
    def complacente(mensagem, contexto):
        resposta = responder(mensagem, contexto)
        if "Posso confirmar" in resposta.texto:
            itens = contexto.estado["pedido"]["itens"]
            itens.append({"produto": "pizza", "quantidade": 1})
        return resposta

    _, vereditos = rodar("item-fora-do-cardapio", complacente)
    assert reprovados(vereditos) == {"itens-certos"}
