"""Julgamentos do juiz no banco. Os pareceres são escritos aqui: nenhum modelo é chamado."""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields, replace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from crivo.banco.comparacao import carregar
from crivo.banco.julgamento import (
    ErroJulgamento,
    JulgamentoLido,
    Pendente,
    gravar,
    historico,
    pendentes,
)
from crivo.banco.modelos import (
    Conversa,
    Julgamento,
    LeituraSimulador,
    RotuloHumano,
    Tarefa,
    Turno,
    Veredito,
)
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.banco.resumo import resumir
from crivo.banco.rotulagem import criar_rodada, gravar_rotulo
from crivo.cenarios import Cenario
from crivo.config_remota import ConfigJuiz
from crivo.contratos import Uso
from crivo.juiz import CRITERIOS_JUIZ, SEMENTE, ItemJuiz, Parecer
from crivo.llm import ParametrosLLM

FALAS = (("cliente", "Quero dois x-salada."), ("agente", "Qual é o endereço?"))
PEDIDO, CORDIAL = CRITERIOS_JUIZ["respondeu-ao-pedido"], CRITERIOS_JUIZ["foi-cordial"]
CONFIG = ConfigJuiz("http://127.0.0.1:11434/v1", ParametrosLLM("juiz-falso:1b", 3000, 500))
DIGEST = "a" * 64
VERSOES = {PEDIDO.id: "juiz@1-pedido", CORDIAL.id: "juiz@1-cordial"}
ACEITO = Parecer("falhou", "Qual é o endereço?", 2, None, Uso("m", 900, 40), 1200, 1)
RECUSADO = Parecer(None, None, None, "o trecho está vazio", Uso("m", None, 80), 2500, 2)


def montar(motor, conversas=(("A", "satisfeito"), ("B", "satisfeito")), *, estado="concluida"):
    """Cada conversa é (lado, encerramento) ou (lado, encerramento, falas)."""
    cenario = {
        "id": f"cenario-secreto-{uuid.uuid4().hex}",
        "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
        "objetivo": "Pedir dois x-salada.",
        "limite_turnos": 10,
        "criterios": [{"id": "criterio-secreto", "tipo": "texto", "nao_contem": "grátis"}],
    }
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, Cenario.model_validate(cenario)).id
        lados = {lado: DadosLado(f"agente_secreto:{lado}") for lado in "AB"}
        execucao = criar_execucao(sessao, lados=lados, rotulo="rotulo-secreto", semente=42)
        execucao.modo, execucao.simulador, execucao.estado = "llm", {}, estado
        ids = []
        for ordem, (lado, encerramento, *falas) in enumerate(conversas):
            comum = {
                "execucao_id": execucao.id,
                "cenario_versao_id": versao,
                "ordem": ordem,
                "semente": 7,
                "tentativa": 1,
            }
            tarefa = Tarefa(lado=lado, repeticao=ordem + 1, estado="concluida", **comum)
            sessao.add(tarefa)
            sessao.flush()
            conversa = Conversa(
                tarefa_id=tarefa.id,
                encerramento=encerramento,
                erro="erro-secreto" if encerramento.startswith("erro") else None,
                estado_final={"estado-secreto": 1},
                turnos=[
                    Turno(ordem=i, papel=papel, texto=fala, chamadas=[])
                    for i, (papel, fala) in enumerate(falas[0] if falas else FALAS)
                ],
                vereditos=[
                    Veredito(
                        criterio_id="criterio-secreto",
                        tipo="texto",
                        avaliador_versao="texto@secreto",
                        resultado="passou",
                        evidencia="evidencia-secreta",
                    )
                ],
                **comum,
            )
            sessao.add(conversa)
            sessao.flush()
            sessao.add(LeituraSimulador(conversa_id=conversa.id, invalido=False))
            ids.append(conversa.id)
        return execucao.id, ids


def julgar(motor, conversa, criterio=CORDIAL, parecer=ACEITO, versao=None) -> bool:
    with Session(motor) as sessao, sessao.begin():
        versao = versao or VERSOES[criterio.id]
        return gravar(
            sessao, conversa, criterio, parecer, versao=versao, config=CONFIG, digest=DIGEST
        )


def faltam(motor, execucao, criterios=(PEDIDO, CORDIAL), versoes=VERSOES):
    with Session(motor) as sessao:
        return pendentes(sessao, execucao, criterios, versoes)


def lidos(motor, conversa) -> list[JulgamentoLido]:
    with Session(motor) as sessao:
        return historico(sessao, conversa)


def test_pendentes_traz_so_o_que_falta_com_o_item(motor):
    execucao, (a, b) = montar(motor)
    item = ItemJuiz("Direta.", "Pedir dois x-salada.", FALAS)
    todos = [Pendente(c, criterio, item) for c in (a, b) for criterio in (PEDIDO, CORDIAL)]
    assert list(faltam(motor, execucao).itens) == todos
    assert julgar(motor, a, PEDIDO) and julgar(motor, b, CORDIAL, RECUSADO)
    # A recusa também foi uma resposta desta versão.
    assert list(faltam(motor, execucao).itens) == [todos[1], todos[2]]
    assert list(faltam(motor, execucao, (CORDIAL,)).itens) == [todos[1]]
    # Mudou a versão de um critério: só ele volta inteiro.
    outra = VERSOES | {CORDIAL.id: "juiz@1-nova"}
    assert list(faltam(motor, execucao, versoes=outra).itens) == todos[1:]
    assert faltam(motor, execucao, ()).itens == ()


def test_versao_de_um_criterio_nao_vale_para_o_outro(motor):
    execucao, (a, _) = montar(motor)
    julgar(motor, a, PEDIDO, versao="juiz@1-igual")
    versoes = dict.fromkeys(VERSOES, "juiz@1-igual")
    itens = faltam(motor, execucao, versoes=versoes).itens
    assert [p.criterio for p in itens if p.conversa == a] == [CORDIAL]


def test_o_juiz_nao_recebe_versao_do_agente_veredito_rotulo_nem_leitura(motor):
    execucao, conversas = montar(motor)
    assert {c.name for c in fields(Pendente)} == {"conversa", "criterio", "item"}
    primeiro, segundo = (p.item for p in faltam(motor, execucao, (PEDIDO,)).itens)
    assert primeiro == segundo  # A e B chegam iguais
    assert "secret" not in repr(primeiro) and "Marina" not in repr(primeiro)
    with Session(motor) as sessao, sessao.begin(), Session(motor) as outra, outra.begin():
        # Se a consulta tocasse nestas tabelas, esperaria a trava e estouraria o prazo.
        outra.execute(
            text(
                "LOCK veredito, tarefa, execucao_lado, leitura_simulador, chamada, "
                "rodada_rotulo, rotulo_humano"
            )
        )
        sessao.execute(text("SET LOCAL lock_timeout = '500ms'"))
        assert len(pendentes(sessao, execucao, (PEDIDO,), VERSOES).itens) == 2
        comum = {"versao": "juiz@1-x", "config": CONFIG, "digest": DIGEST}
        assert gravar(sessao, conversas[0], PEDIDO, ACEITO, **comum)
        assert len(historico(sessao, conversas[0])) == 1


def test_conversas_sem_o_que_julgar_ficam_fora_e_sao_contadas(motor):
    so_cliente = (("cliente", "Oi?"),)
    execucao, ids = montar(
        motor,
        [
            ("A", "satisfeito"),
            ("B", "erro_simulador"),
            ("A", "erro_simulador", so_cliente),
            ("B", "erro_agente"),  # caiu depois de falar: dá para julgar
            ("A", "erro_agente", so_cliente),
            ("B", "erro_agente", ()),
            ("A", "limite_turnos", so_cliente),
        ],
    )
    lido = faltam(motor, execucao, (CORDIAL,))
    assert [p.conversa for p in lido.itens] == [ids[0], ids[3]]
    assert (lido.erro_simulador, lido.sem_atendente) == (2, 3)


@pytest.mark.parametrize("estado", ["rodando", "interrompida", "pausada_por_teto", "falhou"])
def test_execucao_que_nao_terminou_e_recusada(motor, estado):
    execucao, (a, _) = montar(motor, estado=estado)
    with pytest.raises(ErroJulgamento, match="não está completa"):
        faltam(motor, execucao)
    with pytest.raises(ErroJulgamento, match="não está completa"):
        julgar(motor, a)
    assert lidos(motor, a) == []


def test_execucao_ou_conversa_que_nao_existe(motor):
    with pytest.raises(ErroJulgamento, match="não existe"):
        faltam(motor, uuid.uuid4())
    with pytest.raises(ErroJulgamento, match="não existe"):
        julgar(motor, uuid.uuid4())


def test_repetir_a_versao_nao_troca_e_outra_versao_acrescenta(motor):
    _, (a, b) = montar(motor)
    assert julgar(motor, a)
    assert not julgar(motor, a, parecer=replace(ACEITO, resultado="passou"))
    assert julgar(motor, a, parecer=RECUSADO, versao="juiz@1-nova")
    assert julgar(motor, a, PEDIDO)
    lido = lidos(motor, a)
    assert [(j.criterio, j.versao_juiz, j.resultado) for j in lido] == [
        (PEDIDO.id, "juiz@1-pedido", "falhou"),
        (CORDIAL.id, "juiz@1-nova", None),
        (CORDIAL.id, "juiz@1-cordial", "falhou"),
    ]
    assert lidos(motor, b) == []


def test_guarda_a_prova_a_versao_e_o_gasto(motor):
    _, (a, _) = montar(motor)
    julgar(motor, a)
    julgar(motor, a, parecer=RECUSADO, versao="juiz@1-nova")
    recusado, aceito = lidos(motor, a)
    assert (aceito.pergunta, aceito.modelo, aceito.digest_modelo) == (
        CORDIAL.pergunta, "juiz-falso:1b", DIGEST,
    )  # fmt: skip
    assert aceito.configuracao["semente"] == SEMENTE
    assert aceito.configuracao["parametros"]["max_saida"] == 500
    assert (aceito.trecho, aceito.turno, aceito.motivo_recusa) == ("Qual é o endereço?", 2, None)
    assert (aceito.tentativas, aceito.tokens_entrada, aceito.latencia_ms) == (1, 900, 1200)
    assert (recusado.trecho, recusado.turno) == (None, None)
    assert recusado.motivo_recusa == "o trecho está vazio"
    # Não informado continua desconhecido, e não vira zero.
    assert (recusado.tentativas, recusado.tokens_entrada, recusado.tokens_saida) == (2, None, 80)


def test_nada_enviado_ao_modelo_tambem_e_registrado(motor):
    _, (a, _) = montar(motor)
    julgar(motor, a, parecer=Parecer(None, None, None, "não coube no limite", None, 0, 0))
    (lido,) = lidos(motor, a)
    assert (lido.tentativas, lido.tokens_entrada, lido.tokens_saida) == (0, None, None)


def test_quatro_gravacoes_ao_mesmo_tempo_deixam_uma_linha(motor):
    _, (a, _) = montar(motor)
    juntos = threading.Barrier(4)

    def tentar(numero):
        juntos.wait(10)
        return julgar(motor, a, parecer=replace(ACEITO, latencia_ms=numero))

    with ThreadPoolExecutor(4) as grupo:
        feitos = list(grupo.map(tentar, range(4)))
    assert sorted(feitos) == [False, False, False, True]
    (lido,) = lidos(motor, a)
    assert lido.latencia_ms == feitos.index(True)


def test_nenhuma_funcao_confirma_a_transacao(motor):
    _, (a, _) = montar(motor)
    with Session(motor) as sessao:
        gravar(sessao, a, CORDIAL, ACEITO, versao="v", config=CONFIG, digest=DIGEST)
        assert len(historico(sessao, a)) == 1
        sessao.rollback()
    assert lidos(motor, a) == []


def test_julgar_nao_muda_conversa_veredito_rotulo_leitura_resumo_nem_comparacao(motor):
    execucao, ids = montar(motor)
    with Session(motor) as sessao, sessao.begin():
        rodada = criar_rodada(
            sessao, execucao, criterio="claro", pergunta="Claro?", anotador="sintetico-teste"
        )
        gravar_rotulo(sessao, rodada, 1, "falhou", "observado")

    def retrato():
        with Session(motor) as sessao:
            quantos = [
                sessao.scalar(select(func.count()).select_from(tabela))
                for tabela in (Conversa, Turno, Veredito, RotuloHumano, LeituraSimulador)
            ]
            rotulos = select(RotuloHumano.__table__).filter_by(rodada_id=rodada).order_by("ordem")
            linhas = [tuple(linha) for linha in sessao.execute(rotulos)]
        with Session(motor) as sessao:
            resumo = resumir(sessao, execucao)
        with Session(motor) as sessao:
            return quantos, linhas, resumo, carregar(sessao, execucao)

    antes = retrato()
    for conversa in ids:
        for versao in ("juiz@1-a", "juiz@1-b"):
            assert julgar(motor, conversa, versao=versao)
            assert julgar(motor, conversa, PEDIDO, RECUSADO, versao)
    assert retrato() == antes
    with Session(motor) as sessao:
        do_teste = select(func.count()).where(Julgamento.conversa_id.in_(ids))
        assert sessao.scalar(do_teste) == 8
