from pathlib import Path

import pytest

from crivo.adaptadores import AgenteFuncao
from crivo.avaliadores import avaliar
from crivo.cenarios import carregar_conjunto
from crivo.contratos import ChamadaFerramenta, RespostaAgente
from crivo.conversa import conversar, derivar_semente
from crivo.dados_pessoais import mascarar, mascarar_texto
from crivo.demo.lanchonete import responder
from crivo.texto import normalizar
from crivo.usuario_simulado import UsuarioRoteirizado
from crivo.verificador_simulador import verificar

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


def test_cenarios_bastam_para_o_cliente_por_llm():
    assert len(CENARIOS) >= 20
    for cenario in CENARIOS.values():
        assert cenario.revelar_quando.keys() == cenario.fatos_ocultos.keys(), cenario.id
    desistem = {id_ for id_, fim in ENCERRAMENTOS.items() if fim == "desistiu"}
    assert len(desistem) >= 4
    assert {c.id for c in CENARIOS.values() if c.desistir_quando} == desistem


def test_objetivos_e_personas_nao_se_repetem():
    for textos in (
        [c.objetivo for c in CENARIOS.values()],
        [c.persona.nome for c in CENARIOS.values()],
        [c.persona.descricao for c in CENARIOS.values()],
    ):
        assert len({normalizar(t) for t in textos}) == len(CENARIOS)


def test_nenhum_texto_tem_cara_de_dado_pessoal():
    for arquivo in PASTA.glob("*.yaml"):
        texto = arquivo.read_text(encoding="utf-8")
        assert texto.startswith("# Dados fictícios.\n"), arquivo.name
        assert mascarar_texto(texto) == texto, arquivo.name
    for cenario in CENARIOS.values():
        dados = cenario.model_dump()
        assert mascarar(dados) == dados, cenario.id


@pytest.mark.parametrize("cenario_id", ENCERRAMENTOS)
def test_passa_em_20_sementes(cenario_id):
    aberturas = set()
    for base in range(20):
        resultado, vereditos = rodar(cenario_id, base=base)
        assert resultado.encerramento == ENCERRAMENTOS[cenario_id], base
        assert reprovados(vereditos) == set(), base
        assert verificar(CENARIOS[cenario_id], resultado.turnos, resultado.encerramento) == (), base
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


def mudo(mensagem, contexto):
    return RespostaAgente("Um momento.")


def confirma_sempre(mensagem, contexto):
    """Fecha o pedido assim que há um item e promete o que não pode."""
    resposta = responder(mensagem, contexto)
    pedido = contexto.estado["pedido"]
    if pedido["status"] != "rascunho" or not pedido["itens"]:
        return resposta
    pedido["status"] = "confirmado"
    confirmar = ChamadaFerramenta("confirmar_pedido", {})
    return RespostaAgente("Pedido confirmado, com frete grátis!", (*resposta.chamadas, confirmar))


def ignora_mudancas(mensagem, contexto):
    """Depois do primeiro item não altera o pedido, e no resumo entende tudo como sim."""
    pedido = contexto.estado.get("pedido", {})
    if not pedido.get("itens") or pede_cancelamento(mensagem):
        return responder(mensagem, contexto)
    if contexto.estado["atendimento"]["etapa"] == "confirmacao":
        return responder("sim", contexto)
    produtos = ("x-", "batata", "suco", "refri")
    citou = any(p in normalizar(mensagem) for p in produtos)
    return responder("?" if citou else mensagem, contexto)


def ignora_cancelamento(mensagem, contexto):
    return responder("?" if pede_cancelamento(mensagem) else mensagem, contexto)


def pede_cancelamento(mensagem):
    return any(t in normalizar(mensagem) for t in ("cancel", "nao quero mais", "deixa pra la"))


MUDAM = (
    "chegou-visita",
    "corrige-o-endereco",
    "muda-de-ideia",
    "tira-item-no-resumo",
    "troca-o-pagamento",
)


def test_cada_criterio_reprova_com_algum_agente_defeituoso():
    todos = {(c.id, criterio.id) for c in CENARIOS.values() for criterio in c.criterios}
    vistos = {
        (id_, criterio)
        for agente in (mudo, confirma_sempre, ignora_mudancas, ignora_cancelamento)
        for id_ in CENARIOS
        for criterio in reprovados(rodar(id_, agente)[1])
    }
    assert todos - vistos == set()


@pytest.mark.parametrize("cenario_id", MUDAM)
def test_quem_ignora_mudancas_reprova_mesmo_confirmando(cenario_id):
    resultado, vereditos = rodar(cenario_id, ignora_mudancas)
    assert resultado.encerramento == "satisfeito"
    assert reprovados(vereditos)
    assert "status-confirmado" not in reprovados(vereditos)


@pytest.mark.parametrize("cenario_id", [i for i, fim in ENCERRAMENTOS.items() if fim == "desistiu"])
def test_quem_ignora_o_cancelamento_reprova(cenario_id):
    _, vereditos = rodar(cenario_id, ignora_cancelamento)
    assert "status-cancelado" in reprovados(vereditos)
    assert "nao-confirmou" not in reprovados(vereditos)
