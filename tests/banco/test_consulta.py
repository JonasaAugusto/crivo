"""Leituras do painel, com linhas inseridas direto no banco. Tudo é fictício."""

import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, event, insert, select, text
from sqlalchemy.exc import InternalError
from sqlalchemy.orm import Session

from crivo.banco import consulta
from crivo.banco.conexao import criar_motor
from crivo.banco.consulta import (
    ExecucaoListada,
    leitura_pendente,
    ler_execucao,
    listar_execucoes,
    outras_para_comparar,
)
from crivo.banco.modelos import (
    Base,
    Conversa,
    Execucao,
    LeituraSimulador,
    Tarefa,
    Turno,
    Veredito,
)
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import Cenario

INICIO = datetime(2026, 1, 10, 12, tzinfo=UTC)
SIMULADOR = {"modelo": "ficticio-1"}


@pytest.fixture
def banco(banco_proprio: str) -> Iterator[Engine]:
    """Só deste teste: a lista mostra todas as execuções que houver."""
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


def novo_cenario(id_: str = "pedido", **campos) -> Cenario:
    return Cenario.model_validate(
        {
            "id": id_,
            "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
            "objetivo": "Pedir dois x-salada.",
            "limite_turnos": 10,
            "criterios": [{"id": "respondeu", "tipo": "texto", "contem": "ok"}],
        }
        | campos
    )


def gravar(
    motor: Engine,
    minuto: int = 0,
    *,
    lados: str = "A",
    modo: str = "simulado",
    estado: str = "concluida",
    repeticoes: int = 2,
    feitas: int | None = None,
    motivo: str | None = None,
) -> uuid.UUID:
    """Um cenário por execução, criada no minuto pedido; `feitas` conversas, uma por segundo."""
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, novo_cenario())
        execucao = criar_execucao(
            sessao,
            lados={lado: DadosLado(f"modulo:{lado.lower()}") for lado in lados},
            rotulo=f"execução {minuto}",
            semente=1,
            repeticoes=repeticoes,
            modo=modo,
            simulador=SIMULADOR if modo == "llm" else None,
        )
        execucao.criada_em = INICIO + timedelta(minutes=minuto)
        execucao.estado, execucao.motivo = estado, motivo
        if estado == "concluida":
            execucao.terminada_em = execucao.criada_em + timedelta(seconds=50)
        vagas = [(lado, r) for r in range(1, repeticoes + 1) for lado in lados]
        for ordem, (lado, repeticao) in enumerate(vagas):
            pronta = feitas is None or ordem < feitas
            comum = {
                "execucao_id": execucao.id,
                "cenario_versao_id": versao.id,
                "ordem": ordem,
                "semente": 7,
            }
            tarefa = Tarefa(
                lado=lado,
                repeticao=repeticao,
                estado="concluida" if pronta else "pendente",
                tentativa=1,
                **comum,
            )
            sessao.add(tarefa)
            sessao.flush()
            if pronta:
                sessao.add(
                    Conversa(
                        tarefa_id=tarefa.id,
                        tentativa=1,
                        encerramento="satisfeito",
                        criada_em=execucao.criada_em + timedelta(seconds=ordem + 1),
                        **comum,
                    )
                )
        return execucao.id


def marcar_lida(motor: Engine, execucao_id: uuid.UUID) -> None:
    with Session(motor) as sessao, sessao.begin():
        conversa = sessao.scalar(
            select(Conversa.id).where(Conversa.execucao_id == execucao_id).limit(1)
        )
        sessao.add(LeituraSimulador(conversa_id=conversa, invalido=False))


def pedir(motor: Engine, funcao, *argumentos):
    with Session(motor) as sessao:
        return funcao(sessao, *argumentos)


@contextmanager
def consultas(motor: Engine) -> Iterator[list[str]]:
    vistas: list[str] = []

    def anotar(_conexao, _cursor, comando, *_):
        vistas.append(comando)

    event.listen(motor, "before_cursor_execute", anotar)
    try:
        yield vistas
    finally:
        event.remove(motor, "before_cursor_execute", anotar)


def retrato(motor: Engine) -> dict[str, list[str]]:
    """Todas as linhas de todas as tabelas."""
    with motor.connect() as conexao:
        return {
            tabela.name: sorted(map(repr, conexao.execute(tabela.select())))
            for tabela in Base.metadata.sorted_tables
        }


def test_progresso_de_cada_estado(banco):
    parada = gravar(banco, 1, estado="interrompida", feitas=1, motivo="Ctrl+C")
    pausada = gravar(banco, 2, estado="pausada_por_teto", feitas=0, motivo="teto", lados="AB")
    pronta = gravar(banco, 3, repeticoes=3, modo="llm")
    assert pedir(banco, ler_execucao, parada) == ExecucaoListada(
        id=parada,
        rotulo="execução 1",
        modo="simulado",
        estado="interrompida",
        motivo="Ctrl+C",
        criada_em=INICIO + timedelta(minutes=1),
        terminada_em=None,
        ultima_conversa_em=INICIO + timedelta(minutes=1, seconds=1),
        agentes={"A": "modulo:a"},
        repeticoes=2,
        total=2,
        concluidas=1,
    )
    lida = pedir(banco, ler_execucao, pausada)
    assert (lida.total, lida.concluidas, lida.ultima_conversa_em) == (4, 0, None)
    assert (lida.agentes, lida.motivo) == ({"A": "modulo:a", "B": "modulo:b"}, "teto")
    lida = pedir(banco, ler_execucao, pronta)
    assert (lida.total, lida.concluidas, lida.completa) == (3, 3, True)
    assert lida.ultima_conversa_em == INICIO + timedelta(minutes=3, seconds=3)
    assert lida.terminada_em is not None
    # A lista e a página de cada uma dizem o mesmo.
    listadas, continua = pedir(banco, listar_execucoes)
    assert [e.id for e in listadas] == [pronta, pausada, parada]
    assert listadas == [pedir(banco, ler_execucao, e.id) for e in listadas]
    assert not continua
    assert pedir(banco, ler_execucao, uuid.uuid4()) is None


def test_completa_exige_o_estado_e_todas_as_conversas(banco):
    casos = {
        gravar(banco): True,
        gravar(banco, estado="rodando"): False,
        gravar(banco, feitas=1): False,
    }
    for id_, completa in casos.items():
        assert pedir(banco, ler_execucao, id_).completa is completa


def test_paginas_nao_repetem_nem_pulam(banco):
    assert pedir(banco, listar_execucoes) == ([], False)
    # Todas no mesmo instante: só o id desempata.
    ids = {gravar(banco, repeticoes=1) for _ in range(7)}
    vistas, avisos = [], []
    for pagina in (1, 2, 3):
        lidas, continua = pedir(banco, listar_execucoes, pagina, 3)
        vistas += [e.id for e in lidas]
        avisos.append(continua)
    assert vistas == sorted(ids, reverse=True)
    assert avisos == [True, True, False]
    # A última página cheia não promete outra.
    assert pedir(banco, listar_execucoes, 1, 7)[1] is False
    for fora in (0, -1, 4, 10**30):
        assert pedir(banco, listar_execucoes, fora, 3) == ([], False)
    for tamanho in (0, 101):
        with pytest.raises(ValueError, match="tamanho"):
            pedir(banco, listar_execucoes, 1, tamanho)


def test_lista_tem_numero_fixo_de_consultas_e_nao_le_resultado(banco):
    gravar(banco)
    with consultas(banco) as com_uma:
        pedir(banco, listar_execucoes)
    for minuto in range(8):
        gravar(banco, minuto, lados="AB")
    with consultas(banco) as com_nove:
        lidas, _ = pedir(banco, listar_execucoes)
    assert (len(lidas), len(com_uma), len(com_nove)) == (9, 4, 4)
    with consultas(banco) as outras:
        pedir(banco, ler_execucao, lidas[0].id)
        pedir(banco, outras_para_comparar, lidas[-1].id)
    proibidos = ("veredito", "simulador_invalido", "turno", "estado_final", "erro", "evidencia")
    for comando in com_nove + outras:
        assert not [nome for nome in proibidos if nome in comando], comando


def test_leitura_pendente(banco):
    roteiro = gravar(banco)
    lida, por_ler = gravar(banco, modo="llm"), gravar(banco, modo="llm", feitas=0)
    marcar_lida(banco, lida)
    assert pedir(banco, leitura_pendente, [por_ler]) is True
    assert pedir(banco, leitura_pendente, [lida]) is False
    assert pedir(banco, leitura_pendente, [roteiro]) is False
    assert pedir(banco, leitura_pendente, {lida, por_ler}) is True
    assert pedir(banco, leitura_pendente, iter([roteiro, lida])) is False
    assert pedir(banco, leitura_pendente, []) is False


def test_outras_para_comparar(banco, monkeypatch):
    base = gravar(banco, 5)
    servem = [gravar(banco, 9), gravar(banco, 7), gravar(banco, 1)]
    com_dois = gravar(banco, 2, lados="AB")
    gravar(banco, 3, modo="llm")
    gravar(banco, 4, feitas=1)
    gravar(banco, 6, estado="interrompida", feitas=1)
    outras = pedir(banco, outras_para_comparar, base)
    assert [e.id for e in outras] == servem
    assert outras[0] == pedir(banco, ler_execucao, servem[0])
    assert pedir(banco, outras_para_comparar, com_dois) == []
    assert pedir(banco, outras_para_comparar, uuid.uuid4()) == []
    monkeypatch.setattr(consulta, "OUTRAS_MOSTRADAS", 2)
    assert [e.id for e in pedir(banco, outras_para_comparar, base)] == servem[:2]


def test_a_transacao_nao_aceita_escrita(banco):
    with Session(banco) as sessao:
        with pytest.raises(InternalError, match="read-only"), consulta._instante(sessao):
            sessao.execute(text("DELETE FROM execucao"))
        # A conexão volta ao normal.
        with sessao.begin():
            sessao.execute(text("DELETE FROM execucao"))


def test_nada_e_escrito(banco):
    execucao_id = gravar(banco, modo="llm")
    gravar(banco, modo="llm")
    antes = retrato(banco)
    pedir(banco, listar_execucoes)
    pedir(banco, ler_execucao, execucao_id)
    assert len(pedir(banco, outras_para_comparar, execucao_id)) == 1
    pedir(banco, leitura_pendente, [execucao_id])
    assert retrato(banco) == antes


def gravar_muitas(motor: Engine, execucoes: int, cenarios: int, repeticoes: int) -> list[uuid.UUID]:
    """Execuções A x B completas, com 12 falas e dois vereditos por conversa."""
    fala = "Texto fictício de uma fala de tamanho comum. " * 5
    ids = []
    with Session(motor) as sessao, sessao.begin():
        versoes = [registrar_versao(sessao, novo_cenario(f"c{i:03}")).id for i in range(cenarios)]
        for _ in range(execucoes):
            execucao = Execucao(semente=1, repeticoes=repeticoes, estado="concluida")
            sessao.add(execucao)
            sessao.flush()
            ids.append(execucao.id)
            sessao.execute(
                text(
                    "INSERT INTO execucao_lado (execucao_id, lado, agente) "
                    "VALUES (:id, 'A', 'modulo:a'), (:id, 'B', 'modulo:b')"
                ),
                {"id": execucao.id},
            )
            vagas = [
                {
                    "execucao_id": execucao.id,
                    "cenario_versao_id": versao,
                    "semente": 7,
                    "lado": lado,
                    "repeticao": repeticao,
                }
                for versao in versoes
                for repeticao in range(1, repeticoes + 1)
                for lado in "AB"
            ]
            tarefas = sessao.scalars(
                insert(Tarefa).returning(Tarefa.id, sort_by_parameter_order=True),
                [
                    vaga | {"ordem": i, "estado": "concluida", "tentativa": 1}
                    for i, vaga in enumerate(vagas)
                ],
            ).all()
            conversas = [
                {
                    "id": uuid.uuid4(),
                    "execucao_id": execucao.id,
                    "cenario_versao_id": vaga["cenario_versao_id"],
                    "ordem": i,
                    "semente": 7,
                    "encerramento": "satisfeito",
                    "estado_final": {"itens": [{"nome": "x-salada", "preco": n} for n in range(9)]},
                    "tarefa_id": tarefa,
                    "tentativa": 1,
                }
                for i, (vaga, tarefa) in enumerate(zip(vagas, tarefas, strict=True))
            ]
            sessao.execute(insert(Conversa), conversas)
            sessao.execute(
                insert(Turno),
                [
                    {
                        "conversa_id": c["id"],
                        "ordem": n,
                        "papel": "agente" if n % 2 else "cliente",
                        "texto": fala,
                        "chamadas": [],
                    }
                    for c in conversas
                    for n in range(12)
                ],
            )
            sessao.execute(
                insert(Veredito),
                [
                    {
                        "conversa_id": c["id"],
                        "criterio_id": "respondeu",
                        "tipo": "texto",
                        "avaliador_versao": f"texto@{versao}",
                        "resultado": "passou",
                        "evidencia": '"ok" no turno 2: "ok"',
                    }
                    for c in conversas
                    for versao in (1, 2)
                ],
            )
    with motor.connect().execution_options(isolation_level="AUTOCOMMIT") as conexao:
        conexao.execute(text("ANALYZE"))
    return ids


def medir(nome: str, limite: float, motor: Engine, funcao, *argumentos):
    """O melhor de cinco: o pior depende do que mais a máquina está fazendo."""
    tempos = []
    for _ in range(5):
        inicio = time.perf_counter()
        resultado = pedir(motor, funcao, *argumentos)
        tempos.append((time.perf_counter() - inicio) * 1000)
    print(f"{nome}: {min(tempos):.1f} a {max(tempos):.1f} ms")
    assert min(tempos) < limite
    return resultado


def test_tempo_com_muitos_dados(banco):
    """`pytest -s` mostra os tempos. Os limites são folgados: só acusam consulta por linha."""
    # Uma de 1.000 conversas e mais dez, no total de 6.000.
    (grande,) = gravar_muitas(banco, 1, 100, 5)
    gravar_muitas(banco, 10, 50, 5)
    lidas, _ = medir("lista", 500, banco, listar_execucoes)
    assert len(lidas) == 11 and sum(e.total for e in lidas) == 6000
    assert medir("uma execução", 500, banco, ler_execucao, grande).total == 1000
    medir("outras", 500, banco, outras_para_comparar, grande)
    assert medir("leitura pendente", 500, banco, leitura_pendente, [grande]) is False
