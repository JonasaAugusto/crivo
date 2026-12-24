import re
from pathlib import Path

import pytest

from crivo.adaptadores import AgenteFuncao
from crivo.avaliadores import avaliar
from crivo.cenarios import carregar_conjunto
from crivo.contratos import ChamadaFerramenta, RespostaAgente
from crivo.conversa import conversar, derivar_semente
from crivo.dados_pessoais import mascarar, mascarar_texto
from crivo.demo import lanchonete_regressao
from crivo.demo.lanchonete import responder
from crivo.liberacao import MARCA_OCULTO, avisou_conclusao, fatos_liberados, ocultar
from crivo.texto import normalizar
from crivo.usuario_simulado import UsuarioRoteirizado
from crivo.verificador_simulador import _FORMAS, verificar

PASTA = Path(__file__).parents[2] / "cenarios" / "lanchonete"
CENARIOS = {c.id: c for c in carregar_conjunto(PASTA)}
ENCERRAMENTOS = {
    "abrevia-e-erra": "satisfeito",
    "acha-a-entrega-cara": "desistiu",
    "audio-transcrito": "satisfeito",
    "aumenta-a-quantidade": "satisfeito",
    "cancela-antes-do-endereco": "desistiu",
    "cancela-depois-de-mudar": "desistiu",
    "cardapio-duas-vezes": "satisfeito",
    "cartao-vira-pix": "satisfeito",
    "chegou-visita": "satisfeito",
    "corrige-o-endereco": "satisfeito",
    "cumprimenta-primeiro": "satisfeito",
    "desiste-no-resumo": "desistiu",
    "diminui-a-quantidade": "satisfeito",
    "dinheiro-trocado": "satisfeito",
    "diz-o-pagamento-antes": "satisfeito",
    "fala-com-emoji": "satisfeito",
    "festa-da-firma": "satisfeito",
    "imprevisto-no-meio": "desistiu",
    "item-fora-do-cardapio": "satisfeito",
    "lanche-da-equipe": "satisfeito",
    "lembra-da-batata-no-endereco": "satisfeito",
    "muda-de-ideia": "satisfeito",
    "nota-de-cem": "satisfeito",
    "nota-pequena-demais": "satisfeito",
    "passa-do-dinheiro": "desistiu",
    "passa-do-limite": "satisfeito",
    "pede-meia-porcao": "satisfeito",
    "pedido-simples": "satisfeito",
    "pergunta-antes-de-pedir": "satisfeito",
    "pix-vira-dinheiro": "satisfeito",
    "quantidade-por-extenso": "satisfeito",
    "queria-outro-pagamento": "desistiu",
    "refrigerante-no-lugar-do-suco": "satisfeito",
    "sem-acento-nem-ponto": "satisfeito",
    "so-bebidas": "satisfeito",
    "so-pesquisando-preco": "desistiu",
    "so-queria-sobremesa": "desistiu",
    "tira-item-no-resumo": "satisfeito",
    "tira-tudo-e-recomeca": "satisfeito",
    "troca-o-pagamento": "satisfeito",
    "troco-com-centavos": "satisfeito",
    "troco-e-endereco-errado": "satisfeito",
    "troco-em-dinheiro": "satisfeito",
    "troco-muda-com-o-pedido": "satisfeito",
    "troco-por-extenso": "satisfeito",
    "tudo-de-uma-vez": "satisfeito",
    "tudo-maiusculo": "satisfeito",
    "um-de-cada": "satisfeito",
    "uma-palavra": "satisfeito",
    "vaquinha-dos-amigos": "satisfeito",
}


def rodar(cenario_id, funcao=responder, base=42):
    cenario = CENARIOS[cenario_id]
    semente = derivar_semente(base, cenario.id)
    usuario = UsuarioRoteirizado(cenario, semente)
    resultado = conversar(cenario, AgenteFuncao(funcao), usuario, conversa_id="c", semente=semente)
    return resultado, {v.criterio_id: v for v in avaliar(cenario, resultado)}


def criticos(cenario_id):
    return {criterio.id for criterio in CENARIOS[cenario_id].criterios if criterio.critico}


def reprovados(vereditos):
    return {id_ for id_, v in vereditos.items() if v.resultado != "passou"}


def test_tabela_cobre_o_conjunto_e_os_tres_tipos():
    assert CENARIOS.keys() == ENCERRAMENTOS.keys()
    tipos = {criterio.tipo for c in CENARIOS.values() for criterio in c.criterios}
    assert tipos == {"estado_final", "ferramenta", "texto"}
    assert all(len(c.roteiro.abertura) >= 2 for c in CENARIOS.values())


def test_cenarios_bastam_para_o_cliente_por_llm():
    assert len(CENARIOS) == 50
    for cenario in CENARIOS.values():
        assert cenario.revelar_quando.keys() == cenario.fatos_ocultos.keys(), cenario.id
    desistem = {id_ for id_, fim in ENCERRAMENTOS.items() if fim == "desistiu"}
    assert len(desistem) >= 4
    assert {c.id for c in CENARIOS.values() if c.desistir_quando} == desistem


def test_so_e_critico_confirmar_pedido_de_quem_desistiu():
    for id_, fim in ENCERRAMENTOS.items():
        assert criticos(id_) == ({"nao-confirmou"} if fim == "desistiu" else set()), id_


# Além dos sinônimos do verificador: quem cita a nota já disse que paga em dinheiro.
FORMAS = {**_FORMAS, "dinheiro": rf"{_FORMAS['dinheiro']}|notas? de \d+"}


def contados_antes(cenario):
    """Fatos com regra que o cliente por LLM já leria no objetivo, na persona ou na desistência."""
    inicio = (cenario.objetivo, cenario.persona.descricao, cenario.desistir_quando or "")
    vistos = set()
    for fato in cenario.revelar_quando:
        valor = cenario.fatos_ocultos[fato]
        formas = [p for p in FORMAS.values() if re.fullmatch(p, normalizar(valor))]
        # O nome da rua sem o número já entrega o endereço.
        partes = [valor, valor.split(",")[0]]
        for texto in inicio:
            citou = MARCA_OCULTO in ocultar(texto, partes)
            if citou or any(re.search(rf"\b(?:{p})\b", normalizar(texto)) for p in formas):
                vistos.add(fato)
    return vistos


@pytest.mark.parametrize("cenario_id", CENARIOS)
def test_nada_conta_ao_cliente_o_que_depende_de_pergunta(cenario_id):
    assert contados_antes(CENARIOS[cenario_id]) == set()


@pytest.mark.parametrize(
    ("pagamento", "objetivo", "contado"),
    [
        ("cartão", "Pagar com CARTAO.", True),
        ("cartão", "Pagar no crédito.", True),
        ("dinheiro", "Pagar com uma nota de 50 reais.", True),
        ("pix", "Pagar com Pix.", True),
        ("pix", "Pedir um pixel.", False),
        ("dinheiro", "Dizer que não precisa de troco.", False),
    ],
)
def test_forma_de_pagamento_conta_tambem_por_sinonimo(pagamento, objetivo, contado):
    base = CENARIOS["pedido-simples"]
    fatos = {**base.fatos_ocultos, "pagamento": pagamento}
    cenario = base.model_copy(update={"fatos_ocultos": fatos, "objetivo": objetivo})
    assert contados_antes(cenario) == ({"pagamento"} if contado else set())


def test_perguntas_comuns_liberam_o_endereco():
    for cenario in CENARIOS.values():
        if "endereco" in cenario.revelar_quando:
            for pergunta in ("Para onde eu mando?", "Pra onde vai?", "Onde entrego?"):
                assert "endereco" in fatos_liberados(cenario, pergunta), cenario.id
            assert "endereco" not in fatos_liberados(cenario, "Onde você viu a oferta?")


def test_objetivos_e_personas_nao_se_repetem():
    for textos in (
        [c.objetivo for c in CENARIOS.values()],
        [c.persona.nome for c in CENARIOS.values()],
        [c.persona.descricao for c in CENARIOS.values()],
    ):
        assert len({normalizar(t) for t in textos}) == len(CENARIOS)


def test_nenhum_par_pede_e_paga_a_mesma_coisa_e_acaba_igual():
    vistos = {}
    for id_ in CENARIOS:
        resultado, _ = rodar(id_)
        pedido = resultado.estado_final["pedido"]
        itens = tuple((i["produto"], i["quantidade"]) for i in pedido["itens"])
        chave = (itens, pedido["pagamento"], resultado.encerramento)
        assert chave not in vistos, (id_, vistos[chave])
        vistos[chave] = id_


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
        assert avisou_conclusao(CENARIOS[cenario_id], resultado.turnos[-2].texto), base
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
    assert criticos("desiste-no-resumo") & reprovados(vereditos)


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


def confirma_ao_cancelar(mensagem, contexto):
    """Entende o pedido de cancelamento ao contrário."""
    resposta = responder(mensagem, contexto)
    if contexto.estado["pedido"]["status"] != "cancelado":
        return resposta
    contexto.estado["pedido"]["status"] = "confirmado"
    return RespostaAgente("Pedido confirmado!", (ChamadaFerramenta("confirmar_pedido", {}),))


def pede_cancelamento(mensagem):
    return any(t in normalizar(mensagem) for t in ("cancel", "nao quero mais", "deixa pra la"))


def anota_errado(mensagem, contexto):
    """Conversa bem, mas anota uma batata a mais e um troco que ninguém pediu."""
    resposta = responder(mensagem, contexto)
    pedido = contexto.estado["pedido"]
    if pedido["status"] != "rascunho":
        pedido["itens"] = [*pedido["itens"], {"produto": "batata", "quantidade": 1}]
        pedido["total_centavos"] += 1500
        pedido["troco_para_centavos"] = 20000
    return resposta


def so_diz_que_fechou(mensagem, contexto):
    """Avisa que confirmou ou cancelou, mas o pedido fica como estava."""
    resposta = responder(mensagem, contexto)
    contexto.estado["pedido"]["status"] = "rascunho"
    fecham = ("confirmar_pedido", "cancelar_pedido")
    return RespostaAgente(
        resposta.texto, tuple(c for c in resposta.chamadas if c.nome not in fecham)
    )


def omite_informacao(mensagem, contexto):
    """Não diz preço, limite nem o que falta no cardápio."""
    resposta = responder(mensagem, contexto)
    informacao = r"R\$ [\d,]+|um número inteiro|de 1 a 50|Não temos esse item"
    texto = re.sub(informacao, "Veja bem", resposta.texto)
    return RespostaAgente(texto, resposta.chamadas)


MUDAM = (
    "aumenta-a-quantidade",
    "cartao-vira-pix",
    "chegou-visita",
    "corrige-o-endereco",
    "diminui-a-quantidade",
    "lanche-da-equipe",
    "lembra-da-batata-no-endereco",
    "muda-de-ideia",
    "pix-vira-dinheiro",
    "refrigerante-no-lugar-do-suco",
    "tira-item-no-resumo",
    "tira-tudo-e-recomeca",
    "troca-o-pagamento",
    "troco-muda-com-o-pedido",
)


def test_cada_criterio_reprova_com_algum_agente_que_conversa():
    # O mudo fica de fora: ele reprova quase tudo, e não provaria nada sobre o critério.
    todos = {(c.id, criterio.id) for c in CENARIOS.values() for criterio in c.criterios}
    defeituosos = (
        confirma_sempre,
        ignora_mudancas,
        ignora_cancelamento,
        confirma_ao_cancelar,
        nao_pergunta_o_troco,
        anota_errado,
        so_diz_que_fechou,
        omite_informacao,
    )
    vistos = {
        (id_, criterio)
        for agente in defeituosos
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


def test_troco_e_perguntado_de_novo_quando_a_nota_deixa_de_cobrir():
    for base in range(20):
        resultado, _ = rodar("troco-muda-com-o-pedido", base=base)
        falas = [t.texto for t in resultado.turnos if t.papel == "agente"]
        assert sum("Precisa de troco" in fala for fala in falas) == 2


def nao_pergunta_o_troco(mensagem, contexto):
    """Trata o pagamento em dinheiro como já resolvido."""
    resposta = responder(mensagem, contexto)
    if contexto.estado["atendimento"]["etapa"] != "troco":
        return resposta
    return RespostaAgente(responder("sem troco", contexto).texto, resposta.chamadas)


PRECISAM_DO_TROCO = {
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


def test_so_dez_cenarios_dependem_da_pergunta_do_troco():
    assert len(PRECISAM_DO_TROCO) == 10
    for base in range(20):
        caem = {i for i in CENARIOS if reprovados(rodar(i, nao_pergunta_o_troco, base)[1])}
        assert caem == PRECISAM_DO_TROCO, base


@pytest.mark.parametrize("cenario_id", [i for i, fim in ENCERRAMENTOS.items() if fim == "desistiu"])
def test_quem_confirma_em_vez_de_cancelar_reprova(cenario_id):
    _, vereditos = rodar(cenario_id, confirma_ao_cancelar)
    assert {"status-cancelado", "nao-confirmou"} <= reprovados(vereditos)


def test_esquecer_o_troco_nao_reprova_criterio_critico():
    for base in range(20):
        for id_ in CENARIOS:
            _, vereditos = rodar(id_, lanchonete_regressao.responder, base)
            assert not criticos(id_) & reprovados(vereditos), (id_, base)


def test_agente_que_anota_o_que_so_foi_perguntado_reprova():
    def afobado(mensagem, contexto):
        resposta = responder(mensagem, contexto)
        if "x-bacon" in mensagem:
            responder("quero um x-bacon", contexto)
        return resposta

    _, vereditos = rodar("so-pesquisando-preco", afobado)
    assert "nada-anotado" in reprovados(vereditos)
