"""Rotulagem às cegas. As linhas são inseridas direto, sem motor nem LLM."""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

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
from crivo.banco.rotulagem import (
    ErroRotulagem,
    ItemCego,
    criar_rodada,
    ler_item,
    listar_rodadas,
)
from crivo.cenarios import Cenario

FALAS = (("cliente", "Quero dois x-salada."), ("agente", "Qual é o endereço?"))
PERGUNTA = "O atendente respondeu ao que o cliente pediu?"


def montar(motor, conversas, *, estado="concluida", falas=FALAS) -> uuid.UUID:
    """Cada conversa é (lado, encerramento). Tudo o que a tela não pode ver diz "secreto"."""
    cenario = {
        "id": f"cenario-secreto-{uuid.uuid4().hex}",
        "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
        "objetivo": "Pedir dois x-salada.",
        "limite_turnos": 10,
        "criterios": [{"id": "criterio-secreto", "tipo": "texto", "nao_contem": "grátis"}],
    }
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, Cenario.model_validate(cenario)).id
        execucao = criar_execucao(
            sessao,
            lados={
                lado: DadosLado(f"agente_secreto:{lado}", modelo=f"modelo-secreto-{lado}")
                for lado in "AB"
            },
            rotulo="rotulo-secreto",
            semente=42,
        )
        execucao.modo, execucao.simulador, execucao.estado = "llm", {}, estado
        for ordem, (lado, encerramento) in enumerate(conversas):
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
                simulador_invalido=[
                    {"motivo": "inventou_fato", "turno": 1, "trecho": "trecho-secreto"}
                ],
                turnos=[
                    Turno(
                        ordem=i,
                        papel=papel,
                        texto=texto,
                        chamadas=[{"nome": "ferramenta_secreta", "argumentos": {}}],
                    )
                    for i, (papel, texto) in enumerate(falas)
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
        return execucao.id


def varias(a: int, b: int) -> list[tuple[str, str]]:
    return [("A", "satisfeito")] * a + [("B", "satisfeito")] * b


def criar(motor, execucao_id, **campos) -> uuid.UUID:
    campos = {"criterio": "claro", "pergunta": PERGUNTA, "anotador": "autor"} | campos
    with Session(motor) as sessao, sessao.begin():
        return criar_rodada(sessao, execucao_id, **campos)


def item(motor, rodada, ordem) -> ItemCego | None:
    with Session(motor) as sessao:
        return ler_item(sessao, rodada, ordem)


def escolha(motor, rodada) -> list[tuple[uuid.UUID, str]]:
    """As conversas da rodada, em ordem, com o lado de cada uma."""
    with Session(motor) as sessao:
        return [
            tuple(linha)
            for linha in sessao.execute(
                select(Conversa.id, Tarefa.lado)
                .join(RotuloHumano, RotuloHumano.conversa_id == Conversa.id)
                .join(Tarefa, Tarefa.id == Conversa.tarefa_id)
                .where(RotuloHumano.rodada_id == rodada)
                .order_by(RotuloHumano.ordem)
            )
        ]


def gravados(motor, rodada) -> list[RotuloHumano]:
    with Session(motor) as sessao:
        return list(
            sessao.scalars(
                select(RotuloHumano).filter_by(rodada_id=rodada).order_by(RotuloHumano.ordem)
            )
        )


def rodada_de(motor, id_):
    with Session(motor) as sessao:
        (achada,) = [r for r in listar_rodadas(sessao) if r.id == id_]
        return achada


@pytest.mark.parametrize(
    ("a", "b", "pedidas", "por_lado"),
    [
        (30, 30, 20, {"A": 10, "B": 10}),
        (30, 3, 20, {"A": 17, "B": 3}),
        (4, 2, 20, {"A": 4, "B": 2}),
        (5, 0, 3, {"A": 3}),
    ],
)
def test_escolha_equilibrada_e_embaralhada(motor, a, b, pedidas, por_lado):
    execucao_id = montar(motor, varias(a, b))
    rodada = criar(motor, execucao_id, quantidade=pedidas)
    escolhidas = escolha(motor, rodada)
    lados = [lado for _, lado in escolhidas]
    assert {lado: lados.count(lado) for lado in por_lado} == por_lado
    assert len(set(escolhidas)) == sum(por_lado.values()) == rodada_de(motor, rodada).total
    if a == b:
        assert lados not in (sorted(lados), sorted(lados, reverse=True))
        assert lados not in (["A", "B"] * 10, ["B", "A"] * 10)


def test_quantidade_impar_difere_em_uma_conversa(motor):
    rodada = criar(motor, montar(motor, varias(9, 9)), quantidade=7)
    lados = [lado for _, lado in escolha(motor, rodada)]
    assert abs(lados.count("A") - lados.count("B")) == 1


def test_erro_do_simulador_fica_fora_e_erro_do_agente_entra(motor):
    falas = FALAS[:1]
    execucao_id = montar(motor, [("A", "erro_simulador"), ("B", "erro_agente")], falas=falas)
    rodada = criar(motor, execucao_id)
    assert [lado for _, lado in escolha(motor, rodada)] == ["B"]
    lido = item(motor, rodada, 1)
    assert lido.falas == falas
    assert "secret" not in repr(lido) and "erro" not in repr(lido)


def test_item_nao_tem_como_revelar_versao_veredito_nem_marca(motor):
    assert {campo.name for campo in fields(ItemCego)} == {
        "rodada", "ordem", "total", "pergunta", "cliente", "descricao", "objetivo", "falas",
        "resultado", "observacao",
    }  # fmt: skip
    execucao_id = montar(motor, varias(10, 10))
    rodada = criar(motor, execucao_id)
    proibidos = {"secret", "satisfeito", "inventou_fato", "falhou", "'A'", "'B'", str(execucao_id)}
    proibidos |= {str(id_) for id_, _ in escolha(motor, rodada)}
    itens = [item(motor, rodada, ordem) for ordem in range(1, 21)]
    for lido in itens:
        assert not [valor for valor in proibidos if valor in repr(lido)]
    # A e B do mesmo cenário chegam iguais, a não ser pela posição.
    assert itens == [
        ItemCego(
            rodada=rodada,
            ordem=ordem,
            total=20,
            pergunta=PERGUNTA,
            cliente="Marina Exemplo",
            descricao="Direta.",
            objetivo="Pedir dois x-salada.",
            falas=FALAS,
            resultado=None,
            observacao=None,
        )
        for ordem in range(1, 21)
    ]


def test_ler_item_nao_consulta_veredito_nem_lado(motor):
    rodada = criar(motor, montar(motor, varias(1, 1)))
    with Session(motor) as sessao, sessao.begin():
        # Se a consulta tocasse nestas tabelas, esperaria a trava e estouraria o prazo.
        with Session(motor) as outra, outra.begin():
            outra.execute(text("LOCK veredito, tarefa, execucao_lado, leitura_simulador, chamada"))
            sessao.execute(text("SET LOCAL lock_timeout = '500ms'"))
            assert ler_item(sessao, rodada, 1).falas == FALAS


@pytest.mark.parametrize(
    ("campos", "mensagem"),
    [
        ({"pergunta": " \n\x00"}, "Escreva a pergunta"),
        ({"pergunta": "a" * 501}, "até 500"),
        ({"criterio": ""}, "O critério deve"),
        ({"criterio": "Não vale"}, "O critério deve"),
        ({"criterio": "claro\n"}, "O critério deve"),
        ({"criterio": "a" * 41}, "O critério deve"),
        ({"anotador": "Ana Exemplo"}, "O apelido"),
        ({"anotador": "ana@exemplo.com"}, "O apelido"),
        ({"anotador": "529982247-25"}, "O apelido"),
        ({"quantidade": 0}, "de 1 a 200"),
        ({"quantidade": 201}, "de 1 a 200"),
    ],
)
def test_rodada_recusada_nao_grava_nada(motor, campos, mensagem):
    execucao_id = montar(motor, varias(1, 1))
    with pytest.raises(ErroRotulagem, match=mensagem):
        criar(motor, execucao_id, **campos)
    with Session(motor) as sessao:
        assert not sessao.scalars(select(RodadaRotulo).filter_by(execucao_id=execucao_id)).all()


@pytest.mark.parametrize("estado", ["rodando", "interrompida", "pausada_por_teto", "falhou"])
def test_so_execucao_completa_entra(motor, estado):
    with pytest.raises(ErroRotulagem, match="não está completa"):
        criar(motor, montar(motor, varias(1, 1), estado=estado))


def test_execucao_sem_o_que_rotular(motor):
    with pytest.raises(ErroRotulagem, match="não existe"):
        criar(motor, uuid.uuid4())
    with pytest.raises(ErroRotulagem, match="não tem conversa"):
        criar(motor, montar(motor, [("A", "erro_simulador")]))
    with pytest.raises(ErroRotulagem, match="não tem conversa"):
        criar(motor, montar(motor, varias(1, 0), falas=()))


def test_duas_criacoes_ao_mesmo_tempo_dao_uma_rodada(motor):
    execucao_id = montar(motor, varias(5, 5))
    largada = threading.Barrier(4, timeout=20)

    def tentar(_):
        largada.wait()
        try:
            return criar(motor, execucao_id)
        except ErroRotulagem as erro:
            return str(erro)

    with ThreadPoolExecutor(4) as fila:
        respostas = list(fila.map(tentar, range(4)))
    (rodada,) = [r for r in respostas if isinstance(r, uuid.UUID)]
    assert all("já tem uma rodada" in r for r in respostas if r != rodada)
    assert len(gravados(motor, rodada)) == 10


def test_pergunta_e_mascarada(motor):
    rodada = criar(motor, montar(motor, varias(1, 0)), pergunta="Citou ana@exemplo.com?\x00")
    assert item(motor, rodada, 1).pergunta == "Citou [E-MAIL]?"
