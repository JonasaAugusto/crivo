"""Rodadas em par no banco. Respostas daqui são sintéticas: o apelido é sempre `sintetico-teste`."""

import random
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from crivo.banco.julgamento import gravar as gravar_julgamento
from crivo.banco.modelos import (
    Conversa,
    LeituraSimulador,
    RodadaRotulo,
    RotuloHumano,
    Tarefa,
    Turno,
    Veredito,
)
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.banco.rotulagem import ErroRotulagem, ItemCego, criar_rodada, gravar_rotulo
from crivo.banco.rotulagem_par import (
    AndamentoPar,
    ParCego,
    Ritmo,
    criar_par,
    gravar_par,
    ler_andamento,
    ler_par_cego,
    ritmo,
)
from crivo.cenarios import Cenario
from crivo.config_remota import ConfigJuiz
from crivo.juiz import CRITERIOS_JUIZ, CriterioJuiz, Parecer
from crivo.llm import ParametrosLLM

QUEM = "sintetico-teste"
FALAS = (("cliente", "Quero dois x-salada."), ("agente", "Qual é o endereço?"))
CRITERIOS = (CRITERIOS_JUIZ["respondeu-ao-pedido"], CRITERIOS_JUIZ["foi-cordial"])


def montar(motor, conversas=6, *, estado="concluida"):
    """Metade de cada versão. Um item pode trocar (encerramento, falas) pela posição."""
    if isinstance(conversas, int):
        conversas = [("satisfeito", FALAS)] * conversas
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
        for ordem, (encerramento, falas) in enumerate(conversas):
            comum = {
                "execucao_id": execucao.id,
                "cenario_versao_id": versao,
                "ordem": ordem,
                "semente": 7,
                "tentativa": 1,
            }
            tarefa = Tarefa(lado="AB"[ordem % 2], repeticao=ordem + 1, estado="concluida", **comum)
            sessao.add(tarefa)
            sessao.flush()
            conversa = Conversa(
                tarefa_id=tarefa.id,
                encerramento=encerramento,
                erro="erro-secreto" if encerramento.startswith("erro") else None,
                turnos=[
                    Turno(ordem=i, papel=papel, texto=fala, chamadas=[])
                    for i, (papel, fala) in enumerate(falas)
                ],
                vereditos=[
                    Veredito(
                        criterio_id="criterio-secreto",
                        tipo="texto",
                        avaliador_versao="texto@secreto",
                        resultado="falhou",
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


def criar(motor, execucao, conversas, *, criterios=CRITERIOS, anotador=QUEM):
    with Session(motor) as sessao, sessao.begin():
        return criar_par(
            sessao, execucao, criterios=criterios, anotador=anotador, conversas=conversas
        )


def rodadas_de(motor, execucao) -> list[tuple]:
    with Session(motor) as sessao:
        return [
            tuple(linha)
            for linha in sessao.execute(
                select(RodadaRotulo.criterio, RodadaRotulo.pergunta, RodadaRotulo.anotador)
                .where(RodadaRotulo.execucao_id == execucao)
                .order_by(RodadaRotulo.criterio.desc())
            )
        ]


def ordem_de(motor, rodada) -> list[uuid.UUID]:
    with Session(motor) as sessao:
        return list(
            sessao.scalars(
                select(RotuloHumano.conversa_id)
                .where(RotuloHumano.rodada_id == rodada)
                .order_by(RotuloHumano.ordem)
            )
        )


def ler(motor, par, ordem=1) -> ParCego | None:
    with Session(motor) as sessao:
        return ler_par_cego(sessao, *par, ordem)


def andamento(motor, par) -> AndamentoPar | None:
    with Session(motor) as sessao:
        return ler_andamento(sessao, *par)


def responder(motor, par, ordem, resultados=("passou", "falhou"), observacao="") -> None:
    with Session(motor) as sessao, sessao.begin():
        gravar_par(sessao, *par, ordem, resultados, observacao)


# Criar


def test_as_duas_rodadas_tem_as_mesmas_conversas_na_mesma_ordem_e_as_perguntas_do_juiz(motor):
    execucao, ids = montar(motor, 30)
    escolhidas = ids[:20]
    par = criar(motor, execucao, escolhidas)
    primeira, segunda = (ordem_de(motor, rodada) for rodada in par)
    assert primeira == segunda and sorted(primeira) == sorted(escolhidas)
    assert primeira not in (escolhidas, escolhidas[::-1])
    # Letra por letra: sem máscara, aspas trocadas nem corte.
    assert rodadas_de(motor, execucao) == [(c.id, c.pergunta, QUEM) for c in CRITERIOS]
    assert ler(motor, par).perguntas == tuple(c.pergunta for c in CRITERIOS)
    assert andamento(motor, par) == AndamentoPar(QUEM, 0, 20, 1)


def test_a_ordem_nao_depende_do_apelido_nem_de_como_a_lista_veio(motor):
    execucao, ids = montar(motor, 20)
    um = criar(motor, execucao, ids)
    misturadas = random.Random(1).sample(ids, len(ids))  # noqa: S311
    dois = criar(motor, execucao, misturadas, anotador="sintetico-outro")
    assert ordem_de(motor, um[0]) == ordem_de(motor, dois[0])
    lados = {id_: posicao % 2 for posicao, id_ in enumerate(ids)}
    sequencia = [lados[id_] for id_ in ordem_de(motor, um[0])]
    assert sequencia not in ([0, 1] * 10, [1, 0] * 10, sorted(sequencia), sorted(sequencia)[::-1])


@pytest.mark.parametrize("ocupado", CRITERIOS, ids=lambda c: c.id)
def test_se_uma_das_rodadas_ja_existe_nenhuma_e_criada(motor, ocupado):
    execucao, ids = montar(motor)
    with Session(motor) as sessao, sessao.begin():
        criar_rodada(sessao, execucao, criterio=ocupado.id, pergunta="Outra?", anotador=QUEM)
    antes = rodadas_de(motor, execucao)
    with Session(motor) as sessao, sessao.begin():
        with pytest.raises(ErroRotulagem, match=f"já tem uma rodada do critério {ocupado.id}"):
            criar_par(sessao, execucao, criterios=CRITERIOS, anotador=QUEM, conversas=ids)
        # Quem chama engole o erro e confirma: ainda assim, nada pela metade.
    assert rodadas_de(motor, execucao) == antes and len(antes) == 1


def test_duas_criacoes_ao_mesmo_tempo_dao_um_par(motor):
    execucao, ids = montar(motor)

    def tentar(_):
        try:
            return criar(motor, execucao, ids)
        except ErroRotulagem:
            return None

    with ThreadPoolExecutor(4) as grupo:
        pares = [par for par in grupo.map(tentar, range(4)) if par]
    assert len(pares) == 1 and len(rodadas_de(motor, execucao)) == 2
    assert andamento(motor, pares[0]).total == 6


def test_conversas_que_nao_servem_sao_recusadas_e_nada_e_criado(motor):
    execucao, ids = montar(
        motor, [("satisfeito", FALAS), ("erro_simulador", FALAS), ("erro_agente", ())]
    )
    _, de_outra = montar(motor, 1)
    boa = ids[0]
    for lista, mensagem in (
        ([boa, de_outra[0]], "1 das conversas são de outra execução"),
        ([boa, ids[1]], "erro do cliente simulado"),
        ([boa, ids[2]], "não têm fala"),
        ([boa, uuid.uuid4()], "outra execução"),
        ([boa, boa], "repetida"),
        ([], "de 1 a 200"),
        ([uuid.uuid4() for _ in range(201)], "de 1 a 200"),
    ):
        with pytest.raises(ErroRotulagem, match=mensagem):
            criar(motor, execucao, lista)
    assert rodadas_de(motor, execucao) == []


@pytest.mark.parametrize(
    "criterios",
    [
        CRITERIOS[::-1],
        (CRITERIOS[0], CRITERIOS[0]),
        (CRITERIOS[0], CriterioJuiz("foi-cordial", "Foi cordial?")),
        (CriterioJuiz("outro", "Outro?"), CRITERIOS[1]),
    ],
    ids=["trocados", "repetido", "outra-pergunta", "desconhecido"],
)
def test_so_os_criterios_do_juiz_na_ordem_dele(motor, criterios):
    execucao, ids = montar(motor)
    with pytest.raises(ErroRotulagem, match="na ordem dele"):
        criar(motor, execucao, ids, criterios=criterios)


def test_execucao_ou_apelido_recusados(motor):
    execucao, ids = montar(motor, estado="interrompida")
    with pytest.raises(ErroRotulagem, match="não está completa"):
        criar(motor, execucao, ids)
    with pytest.raises(ErroRotulagem, match="não existe"):
        criar(motor, uuid.uuid4(), ids)
    with pytest.raises(ErroRotulagem, match="apelido"):
        criar(motor, execucao, ids, anotador="Fulana de Tal")


# O que forma par


def test_rodadas_diferentes_nao_formam_par(motor):
    execucao, ids = montar(motor, 4)
    a, b = criar(motor, execucao, ids)
    outra_pessoa = criar(motor, execucao, ids, anotador="sintetico-outro")
    menor = criar(motor, execucao, ids[:3], anotador="sintetico-menor")
    execucao_2, ids_2 = montar(motor, 4)
    outra_execucao = criar(motor, execucao_2, ids_2)
    with Session(motor) as sessao, sessao.begin():
        # A mesma pessoa e as mesmas conversas, com a pergunta e a ordem da tela de uma pergunta.
        avulsa = criar_rodada(sessao, execucao, criterio="claro", pergunta="Claro?", anotador=QUEM)
    assert andamento(motor, (a, b)) is not None
    for par in (
        (b, a),  # a ordem das perguntas é fixa
        (a, a),
        (a, outra_pessoa[1]),
        (a, menor[1]),
        (a, outra_execucao[1]),
        (a, avulsa),
        (avulsa, b),
        (a, uuid.uuid4()),
    ):
        assert andamento(motor, par) is None and ler(motor, par) is None


def test_mesma_pessoa_com_outra_ordem_nao_forma_par(motor):
    execucao, ids = montar(motor, 4)
    with Session(motor) as sessao, sessao.begin():
        rodadas = []
        for criterio, conversas in zip(CRITERIOS, (ids, ids[::-1]), strict=True):
            rodada = RodadaRotulo(
                id=uuid.UUID(int=len(rodadas) + 1),
                execucao_id=execucao,
                criterio=criterio.id,
                pergunta="P?",
                anotador=QUEM,
            )
            sessao.add(rodada)
            sessao.flush()
            for ordem, conversa in enumerate(conversas, 1):
                sessao.add(RotuloHumano(rodada_id=rodada.id, ordem=ordem, conversa_id=conversa))
            rodadas.append(rodada.id)
    assert andamento(motor, rodadas) is None and ler(motor, rodadas) is None


# Às cegas


def test_o_par_nao_tem_como_revelar_versao_veredito_nem_juiz(motor):
    de_um = {campo.name for campo in fields(ItemCego)}
    plural = {
        "rodada": "rodadas",
        "pergunta": "perguntas",
        "resultado": "resultados",
        "observacao": "observacoes",
    }
    assert {campo.name for campo in fields(ParCego)} == {plural.get(n, n) for n in de_um}
    execucao, ids = montar(motor, 8)
    par = criar(motor, execucao, ids)
    config = ConfigJuiz("http://127.0.0.1:1/v1", ParametrosLLM("modelo-secreto", 1, 1))
    with Session(motor) as sessao, sessao.begin():
        for id_ in ids:
            parecer = Parecer("falhou", "trecho-secreto", 2, None, None, 1, 1)
            gravar_julgamento(
                sessao, id_, CRITERIOS[0], parecer, versao="v", config=config, digest="a" * 64
            )
    itens = [ler(motor, par, ordem) for ordem in range(1, 9)]
    proibidos = {"secret", "satisfeito", "'A'", "'B'", str(execucao), *map(str, ids)}
    for ordem, item in enumerate(itens, 1):
        assert not [valor for valor in proibidos if valor in repr(item)]
        assert item == ParCego(
            rodadas=par,
            ordem=ordem,
            total=8,
            perguntas=(CRITERIOS[0].pergunta, CRITERIOS[1].pergunta),
            cliente="Marina Exemplo",
            descricao="Direta.",
            objetivo="Pedir dois x-salada.",
            falas=FALAS,
            resultados=(None, None),
            observacoes=(None, None),
        )


def test_nada_daqui_consulta_veredito_julgamento_lado_nem_leitura(motor):
    execucao, ids = montar(motor)
    par = criar(motor, execucao, ids)
    with Session(motor) as sessao, sessao.begin(), Session(motor) as outra, outra.begin():
        # Se a consulta tocasse nestas tabelas, esperaria a trava e estouraria o prazo.
        outra.execute(
            text(
                "LOCK veredito, julgamento, tarefa, execucao_lado, leitura_simulador, chamada, "
                "execucao"
            )
        )
        sessao.execute(text("SET LOCAL lock_timeout = '500ms'"))
        gravar_par(sessao, *par, 1, ("passou", "passou"), "")
        assert ler_par_cego(sessao, *par, 1).falas == FALAS
        assert ler_andamento(sessao, *par).feitos == 1
        assert ritmo(sessao, par[0]) == Ritmo(0, None)


@pytest.mark.parametrize("ordem", [-1, 0, 7, 201, 10**30])
def test_ordem_fora_do_par(motor, ordem):
    execucao, ids = montar(motor)
    par = criar(motor, execucao, ids)
    assert ler(motor, par, ordem) is None
    with pytest.raises(ErroRotulagem, match="não tem a conversa"):
        responder(motor, par, ordem)


# Responder


def test_responder_parar_e_trocar(motor):
    execucao, ids = montar(motor, 3)
    par = criar(motor, execucao, ids)
    responder(motor, par, 1, observacao="ligar para ana@exemplo.com")
    lido = ler(motor, par, 1)
    assert lido.resultados == ("passou", "falhou")
    assert lido.observacoes == ("ligar para [E-MAIL]",) * 2
    assert andamento(motor, par) == AndamentoPar(QUEM, 1, 3, 2)
    responder(motor, par, 1, ("nao_avaliavel", "passou"))
    assert ler(motor, par, 1).resultados == ("nao_avaliavel", "passou")
    for ordem in (2, 3):
        responder(motor, par, ordem)
    assert andamento(motor, par) == AndamentoPar(QUEM, 3, 3, None)


@pytest.mark.parametrize("resultados", [("passou", ""), ("", "passou"), ("passou", "talvez")])
def test_uma_resposta_invalida_nao_grava_a_outra(motor, resultados):
    execucao, ids = montar(motor, 2)
    par = criar(motor, execucao, ids)
    with Session(motor) as sessao, sessao.begin():
        with pytest.raises(ErroRotulagem, match="Escolha uma das três"):
            gravar_par(sessao, *par, 1, resultados, "")
        # Mesmo que quem chama confirme depois do erro.
    assert ler(motor, par, 1).resultados == (None, None)


def test_meia_resposta_vinda_da_tela_de_uma_pergunta_nao_conta_como_feita(motor):
    execucao, ids = montar(motor, 2)
    par = criar(motor, execucao, ids)
    with Session(motor) as sessao, sessao.begin():
        gravar_rotulo(sessao, par[1], 1, "falhou", "")
    assert ler(motor, par, 1).resultados == (None, "falhou")
    assert andamento(motor, par) == AndamentoPar(QUEM, 0, 2, 1)


def test_nenhuma_funcao_confirma_a_transacao(motor):
    execucao, ids = montar(motor, 2)
    with Session(motor) as sessao:
        par = criar_par(sessao, execucao, criterios=CRITERIOS, anotador=QUEM, conversas=ids)
        gravar_par(sessao, *par, 1, ("passou", "passou"), "")
        sessao.rollback()
    assert rodadas_de(motor, execucao) == []


# Ritmo


def marcar(motor, segundos, trocadas=None) -> Ritmo:
    """Respostas nos segundos dados, contados do começo. Nulo = sem resposta."""
    execucao, ids = montar(motor, len(segundos))
    par = criar(motor, execucao, ids)
    comeco = datetime(2026, 1, 5, 9, tzinfo=UTC)
    with Session(motor) as sessao, sessao.begin():
        for ordem, segundo in enumerate(segundos, 1):
            if segundo is not None:
                quando = comeco + timedelta(seconds=(trocadas or {}).get(ordem, segundo))
                sessao.execute(
                    update(RotuloHumano)
                    .where(RotuloHumano.rodada_id == par[0], RotuloHumano.ordem == ordem)
                    .values(resultado="passou", rotulado_em=quando)
                )
        return ritmo(sessao, par[0])


def test_ritmo_so_aparece_com_cinco_intervalos(motor):
    assert marcar(motor, [None, None]) == Ritmo(0, None)
    assert marcar(motor, [0, 10, 20, 30, 40]) == Ritmo(4, None)
    assert marcar(motor, [0, 10, 20, 30, 40, 100, None]) == Ritmo(5, 10.0)


def test_ritmo_e_a_mediana_e_ignora_a_pausa(motor):
    # Intervalos: 10, 20, 300 (no limite), 301 (pausa), um dia, 40, 50 e 30.
    instantes = [0]
    for intervalo in (10, 20, 300, 301, 86_400, 40, 50, 30):
        instantes.append(instantes[-1] + intervalo)
    assert marcar(motor, instantes) == Ritmo(6, 35.0)


def test_resposta_trocada_depois_nao_entra_no_ritmo(motor):
    normais = [n * 10 for n in range(9)]
    assert marcar(motor, normais) == Ritmo(8, 10.0)
    # A terceira foi trocada 4 minutos depois do fim: saem os dois intervalos que a usavam.
    assert marcar(motor, normais, {3: 320}) == Ritmo(6, 10.0)
    assert marcar(motor, normais, {3: 320, 5: 200}) == Ritmo(4, None)
