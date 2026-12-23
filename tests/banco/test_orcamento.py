"""Teto de custo com disputa de verdade e com o PostgreSQL como fiscal."""

import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from crivo.banco.fila import (
    TarefaPerdida,
    TarefaRetirada,
    criar_tarefas,
    devolver_tarefa,
    planejar_tarefas,
    retirar_tarefa,
)
from crivo.banco.modelos import CenarioVersao, Chamada, Execucao
from crivo.banco.orcamento import (
    absorver_orfas,
    espaco_definitivamente_esgotado,
    liquidar,
    reservar,
)
from crivo.banco.repositorio import DadosLado, criar_execucao
from crivo.contratos import Uso

D = Decimal


def preparar(motor, *, teto: str | None = "1", tarefas: int = 1) -> list[TarefaRetirada]:
    """Cria uma execução e devolve as tarefas dela, já retiradas."""
    with Session(motor) as sessao, sessao.begin():
        versao = CenarioVersao(cenario_id=f"teto-{uuid.uuid4().hex}", numero=1, hash="h")
        versao.conteudo = {}
        sessao.add(versao)
        execucao = criar_execucao(
            sessao,
            lados={"A": DadosLado("m:f")},
            rotulo=None,
            semente=1,
            repeticoes=tarefas,
            teto=None if teto is None else D(teto),
        )
        planejadas = planejar_tarefas(
            [(versao.cenario_id, versao.id)], semente=1, lados=("A",), repeticoes=tarefas
        )
        criar_tarefas(sessao, execucao.id, planejadas)
        return [retirar_tarefa(sessao, execucao.id) for _ in range(tarefas)]


def pedir(motor, tarefa, maximo: str, papel="agente"):
    with Session(motor) as sessao, sessao.begin():
        return reservar(sessao, tarefa, papel=papel, turno=1, modelo="m", maximo=D(maximo))


def acertar(motor, tarefa, reserva, custo: str | None, estado="concluida", uso=None):
    with Session(motor) as sessao, sessao.begin():
        custo = None if custo is None else D(custo)
        return liquidar(sessao, tarefa, reserva, estado=estado, uso=uso, custo=custo, latencia_ms=5)


def absorver(motor, tarefa, *filtro) -> int:
    with Session(motor) as sessao, sessao.begin():
        return absorver_orfas(sessao, tarefa.execucao_id, *filtro)


def saldo(motor, tarefa) -> tuple[Decimal, Decimal]:
    """Gasto e reservado."""
    with Session(motor) as sessao:
        consulta = select(Execucao.gasto, Execucao.reservado)
        return tuple(sessao.execute(consulta.where(Execucao.id == tarefa.execucao_id)).one())


def chamadas(motor, tarefa) -> list[Chamada]:
    with Session(motor) as sessao:
        consulta = select(Chamada).where(Chamada.execucao_id == tarefa.execucao_id)
        return list(sessao.scalars(consulta.order_by(Chamada.id)))


def test_16_threads_nunca_passam_do_teto(banco_proprio):
    motor = create_engine(banco_proprio, pool_size=16)
    with motor.begin() as conexao:
        # Conferida pelo PostgreSQL em cada gravação: vale para todos os instantes.
        conexao.execute(
            text("ALTER TABLE execucao ADD CONSTRAINT teto CHECK (gasto + reservado <= teto)")
        )
    tarefas = preparar(motor, teto="10", tarefas=16)
    largada = threading.Barrier(16, timeout=20)
    negadas = []

    def disputar(indice: int) -> None:
        tarefa, sorteio = tarefas[indice], random.Random(indice)  # noqa: S311
        largada.wait()
        while True:
            maximo = D(sorteio.randint(1, 100_000_000)).scaleb(-8)
            papel = sorteio.choice(["agente", "simulador", "juiz"])
            reserva = pedir(motor, tarefa, str(maximo), papel)
            if reserva is None:
                negadas.append(indice)
                with Session(motor) as sessao:
                    if espaco_definitivamente_esgotado(sessao, tarefa.execucao_id, maximo):
                        return
                time.sleep(0.005)
                continue
            if sorteio.random() < 0.2:
                acertar(motor, tarefa, reserva, None, "falhou")
            else:
                custo = D(sorteio.randint(0, int(maximo.scaleb(8)))).scaleb(-8)
                acertar(motor, tarefa, reserva, str(custo))

    with ThreadPoolExecutor(16) as threads:
        futuras = [threads.submit(disputar, indice) for indice in range(16)]
        for futura in futuras:
            futura.result(timeout=40)

    gasto, reservado = saldo(motor, tarefas[0])
    with Session(motor) as sessao:
        total, papeis = sessao.execute(
            select(func.sum(Chamada.debitado), func.count(Chamada.papel.distinct()))
        ).one()
    motor.dispose()
    assert reservado == 0
    assert gasto == total
    assert D(9) < gasto <= D(10)
    assert papeis == 3
    assert negadas


def test_reserva_ocupa_o_espaco_ate_o_acerto(motor):
    (tarefa,) = preparar(motor, teto="1")
    reserva = pedir(motor, tarefa, "0.6")
    assert saldo(motor, tarefa) == (0, D("0.6"))
    assert pedir(motor, tarefa, "0.40000001") is None
    with Session(motor) as sessao:
        assert not espaco_definitivamente_esgotado(sessao, tarefa.execucao_id, D(1))
        assert espaco_definitivamente_esgotado(sessao, tarefa.execucao_id, D("1.00000001"))
    assert acertar(motor, tarefa, reserva, "0.1") == D("0.1")
    assert saldo(motor, tarefa) == (D("0.1"), 0)
    assert pedir(motor, tarefa, "0.9") is not None  # o teto exato é permitido
    assert len(chamadas(motor, tarefa)) == 2  # a negada não deixa registro


def test_sem_teto_tambem_reserva_e_registra(motor):
    (tarefa,) = preparar(motor, teto=None)
    reserva = pedir(motor, tarefa, "1000")
    assert saldo(motor, tarefa) == (0, 1000)
    with Session(motor) as sessao:
        assert not espaco_definitivamente_esgotado(sessao, tarefa.execucao_id, D(10**9))
    acertar(motor, tarefa, reserva, "3", uso=Uso("m\x00-novo", 7, 8))
    (chamada,) = chamadas(motor, tarefa)
    assert (chamada.estado, chamada.modelo) == ("concluida", "m\ufffd-novo")
    assert (chamada.custo, chamada.debitado) == (3, 3)
    assert (chamada.tokens_entrada, chamada.tokens_saida, chamada.latencia_ms) == (7, 8, 5)
    assert (chamada.lado, chamada.papel, chamada.tentativa) == ("A", "agente", 1)


def test_acertar_duas_vezes_nao_muda_valores(motor):
    (tarefa,) = preparar(motor)
    reserva = pedir(motor, tarefa, "0.5")
    acertar(motor, tarefa, reserva, "0.2")
    with pytest.raises(TarefaPerdida, match="já foi acertada"):
        acertar(motor, tarefa, reserva, "0.3")
    assert saldo(motor, tarefa) == (D("0.2"), 0)
    assert chamadas(motor, tarefa)[0].custo == D("0.2")


def test_orfa_vira_gasto_integral_uma_unica_vez(motor):
    (tarefa,) = preparar(motor)
    reserva = pedir(motor, tarefa, "0.3")
    pedir(motor, tarefa, "0.2")
    assert absorver(motor, tarefa) == 2
    assert absorver(motor, tarefa) == 0
    assert saldo(motor, tarefa) == (D("0.5"), 0)
    with pytest.raises(TarefaPerdida):
        acertar(motor, tarefa, reserva, "0.1")
    assert saldo(motor, tarefa) == (D("0.5"), 0)
    gravadas = [(c.estado, c.custo, c.debitado) for c in chamadas(motor, tarefa)]
    assert gravadas == [("orfa", None, D("0.3")), ("orfa", None, D("0.2"))]


def test_absorver_so_uma_tarefa(motor):
    primeira, segunda = preparar(motor, tarefas=2)
    pedir(motor, primeira, "0.3")
    pedir(motor, segunda, "0.2")
    assert absorver(motor, primeira, primeira.id) == 1
    assert saldo(motor, primeira) == (D("0.3"), D("0.2"))


def test_tentativa_antiga_nao_reserva_mas_acerta_o_que_gastou(motor):
    (tarefa,) = preparar(motor)
    reserva = pedir(motor, tarefa, "0.3")
    with Session(motor) as sessao, sessao.begin():
        assert devolver_tarefa(sessao, tarefa)
        nova = retirar_tarefa(sessao, tarefa.execucao_id)
    with pytest.raises(TarefaPerdida):
        pedir(motor, tarefa, "0.1")
    assert saldo(motor, tarefa) == (0, D("0.3"))
    acertar(motor, tarefa, reserva, "0.1")
    assert saldo(motor, tarefa) == (D("0.1"), 0)
    assert pedir(motor, nova, "0.1") is not None
