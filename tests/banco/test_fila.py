"""Fila e trava com disputa de verdade: threads, transações e processos separados."""

import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crivo.banco.fila import (
    ExecucaoEmUso,
    TarefaPerdida,
    concluir_tarefa,
    conferir_posse,
    criar_tarefas,
    devolver_tarefa,
    planejar_tarefas,
    recuperar_tarefas,
    retirar_tarefa,
    trava_execucao,
)
from crivo.banco.modelos import CenarioVersao, Conversa, Tarefa
from crivo.banco.repositorio import DadosLado, criar_execucao
from crivo.contratos import ResultadoConversa, Turno, Veredito
from crivo.conversa import derivar_semente

VERSOES = [(f"cenario-{i}", 100 + i) for i in range(10)]
RESULTADO = ResultadoConversa(
    cenario_id="c",
    semente=1,
    turnos=(Turno("cliente", "Oi"),),
    encerramento="satisfeito",
    estado_final={},
)
VEREDITOS = [Veredito("c", "texto", "passou", "ok", "texto-1")]


def nova_fila(sessao: Session, *, cenarios=1, repeticoes=1, lados=("A",)) -> uuid.UUID:
    versoes = [
        CenarioVersao(cenario_id=f"fila-{uuid.uuid4().hex}", numero=1, hash="h", conteudo={})
        for _ in range(cenarios)
    ]
    sessao.add_all(versoes)
    execucao = criar_execucao(
        sessao, lados={lado: DadosLado("m:f") for lado in lados}, rotulo=None, semente=1
    )
    planejadas = planejar_tarefas(
        [(v.cenario_id, v.id) for v in versoes], semente=1, lados=lados, repeticoes=repeticoes
    )
    criar_tarefas(sessao, execucao.id, planejadas)
    return execucao.id


def estados(sessao: Session, execucao_id: uuid.UUID) -> list[tuple[str, int]]:
    consulta = (
        select(Tarefa.estado, Tarefa.tentativa)
        .where(Tarefa.execucao_id == execucao_id)
        .order_by(Tarefa.ordem)
    )
    return [tuple(linha) for linha in sessao.execute(consulta)]


def conversas(sessao: Session, execucao_id: uuid.UUID) -> int:
    return sessao.scalar(
        select(func.count()).select_from(Conversa).where(Conversa.execucao_id == execucao_id)
    )


# Planejamento


def test_pares_ficam_juntos_em_qualquer_prefixo():
    tarefas = planejar_tarefas(VERSOES, semente=42, lados=("A", "B"), repeticoes=3)
    assert [t.ordem for t in tarefas] == list(range(60))
    abertos = set()
    for tarefa in tarefas:
        abertos ^= {(tarefa.cenario_versao_id, tarefa.repeticao)}
        assert len(abertos) <= 1
    assert not abertos
    assert len({(t.cenario_versao_id, t.lado, t.repeticao) for t in tarefas}) == 60
    assert {t.lado for t in tarefas[::2]} == {"A", "B"}
    assert [t.repeticao for t in tarefas] == sorted(t.repeticao for t in tarefas)


def test_mesma_semente_repete_a_ordem_e_outra_muda():
    def planejar(semente):
        return planejar_tarefas(VERSOES, semente=semente, lados=("A", "B"), repeticoes=2)

    assert planejar(7) == planejar(7)
    assert [t.lado for t in planejar(7)] != [t.lado for t in planejar(8)]


def test_lados_recebem_a_mesma_semente_e_a_repeticao_1_e_a_da_fase_1():
    tarefas = planejar_tarefas(VERSOES, semente=42, lados=("A", "B"), repeticoes=2)
    for primeira, segunda in zip(tarefas[::2], tarefas[1::2], strict=True):
        assert primeira.semente == segunda.semente
    sementes = [t.semente for t in tarefas[::2]]
    assert sementes[:10] == [derivar_semente(42, cenario) for cenario, _ in VERSOES]
    assert sementes[10:] == [derivar_semente(42, f"{cenario}#2") for cenario, _ in VERSOES]
    assert len(set(sementes)) == 20


def test_so_o_lado_a_segue_a_ordem_dos_cenarios():
    tarefas = planejar_tarefas(VERSOES, semente=42, lados=("A",), repeticoes=1)
    assert [t.cenario_versao_id for t in tarefas] == [versao for _, versao in VERSOES]


# Fila


def test_16_threads_retiram_100_tarefas_sem_repetir(motor):
    with Session(motor) as sessao, sessao.begin():
        execucao_id = nova_fila(sessao, cenarios=10, repeticoes=5, lados=("A", "B"))
        nova_fila(sessao)  # outra execução, que não pode ser tocada
    # Motor próprio: o pool padrão tem menos de 16 conexões.
    disputa = create_engine(motor.url, pool_size=16)
    largada = threading.Barrier(16, timeout=20)

    def trabalhar() -> list[tuple[int, int]]:
        largada.wait()
        retiradas = []
        while True:
            with Session(disputa) as sessao, sessao.begin():
                tarefa = retirar_tarefa(sessao, execucao_id)
            if tarefa is None:
                return retiradas
            assert (tarefa.execucao_id, tarefa.tentativa) == (execucao_id, 1)
            retiradas.append((tarefa.ordem, tarefa.id))

    with ThreadPoolExecutor(16) as threads:
        futuras = [threads.submit(trabalhar) for _ in range(16)]
        por_thread = [futura.result(timeout=40) for futura in futuras]
    disputa.dispose()
    todas = [tarefa for retiradas in por_thread for tarefa in retiradas]
    assert sorted(ordem for ordem, _ in todas) == list(range(100))
    assert len({id_ for _, id_ in todas}) == 100
    for retiradas in por_thread:
        assert retiradas == sorted(retiradas)


def test_retirar_pula_a_tarefa_que_outra_transacao_esta_retirando(motor):
    with Session(motor) as sessao, sessao.begin():
        execucao_id = nova_fila(sessao, cenarios=2)
    with Session(motor) as primeira, Session(motor) as segunda:
        assert retirar_tarefa(primeira, execucao_id).ordem == 0
        assert retirar_tarefa(segunda, execucao_id).ordem == 1
        assert retirar_tarefa(segunda, execucao_id) is None
        # Sem commit, a retirada não vale.
        primeira.rollback()
        assert retirar_tarefa(segunda, execucao_id).ordem == 0


def test_concluir_grava_a_conversa_e_encerra_a_tarefa(sessao):
    execucao_id = nova_fila(sessao)
    tarefa = retirar_tarefa(sessao, execucao_id)
    conversa = concluir_tarefa(sessao, tarefa, RESULTADO, VEREDITOS)
    assert (conversa.tarefa_id, conversa.tentativa) == (tarefa.id, 1)
    assert estados(sessao, execucao_id) == [("concluida", 1)]
    assert retirar_tarefa(sessao, execucao_id) is None
    with pytest.raises(TarefaPerdida):
        concluir_tarefa(sessao, tarefa, RESULTADO, VEREDITOS)
    assert not devolver_tarefa(sessao, tarefa)
    assert recuperar_tarefas(sessao, execucao_id) == 0
    assert conversas(sessao, execucao_id) == 1


def test_tentativa_antiga_nao_grava(sessao):
    execucao_id = nova_fila(sessao)
    antiga = retirar_tarefa(sessao, execucao_id)
    assert recuperar_tarefas(sessao, execucao_id) == 1
    # Devolvida e ainda não retirada: o número da tentativa é o mesmo, mas a posse acabou.
    with pytest.raises(TarefaPerdida):
        concluir_tarefa(sessao, antiga, RESULTADO, VEREDITOS)

    nova = retirar_tarefa(sessao, execucao_id)
    assert (nova.id, nova.tentativa) == (antiga.id, 2)
    with pytest.raises(TarefaPerdida, match="tentativa 1"):
        concluir_tarefa(sessao, antiga, RESULTADO, VEREDITOS)
    assert not devolver_tarefa(sessao, antiga)
    assert conversas(sessao, execucao_id) == 0
    assert estados(sessao, execucao_id) == [("rodando", 2)]

    concluir_tarefa(sessao, nova, RESULTADO, VEREDITOS)
    assert conversas(sessao, execucao_id) == 1


def test_concluir_e_recuperar_ao_mesmo_tempo_nao_perdem_o_resultado(motor):
    with Session(motor) as sessao, sessao.begin():
        execucao_id = nova_fila(sessao)
    with Session(motor) as sessao, sessao.begin():
        tarefa = retirar_tarefa(sessao, execucao_id)

    def recuperar() -> int:
        with Session(motor) as sessao, sessao.begin():
            return recuperar_tarefas(sessao, execucao_id)

    with ThreadPoolExecutor(1) as threads:
        with Session(motor) as sessao, sessao.begin():
            conferir_posse(sessao, tarefa)
            recuperacao = threads.submit(recuperar)
            with pytest.raises(TimeoutError):
                recuperacao.result(timeout=0.3)
            concluir_tarefa(sessao, tarefa, RESULTADO, VEREDITOS)
        assert recuperacao.result(timeout=20) == 0
    with Session(motor) as sessao:
        assert estados(sessao, execucao_id) == [("concluida", 1)]


def test_falha_ao_gravar_deixa_a_tarefa_com_quem_a_tem(sessao):
    execucao_id = nova_fila(sessao)
    tarefa = retirar_tarefa(sessao, execucao_id)
    with pytest.raises(IntegrityError):
        concluir_tarefa(sessao, tarefa, RESULTADO, VEREDITOS * 2)
    assert conversas(sessao, execucao_id) == 0
    assert estados(sessao, execucao_id) == [("rodando", 1)]
    assert devolver_tarefa(sessao, tarefa)
    assert estados(sessao, execucao_id) == [("pendente", 1)]


# Trava

SEGURAR = """
import sys, time, uuid
from crivo.banco.conexao import criar_motor
from crivo.banco.fila import trava_execucao

with trava_execucao(criar_motor(sys.stdin.readline().strip()), uuid.UUID(sys.argv[1])):
    print("obtida", flush=True)
    time.sleep(60)
"""


def test_morte_do_outro_processo_libera_a_trava(motor, banco_url):
    execucao_id = uuid.uuid4()
    outro = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", SEGURAR, str(execucao_id)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        # A URL vai pela entrada padrão para a senha não aparecer na lista de processos.
        outro.stdin.write(banco_url + "\n")
        outro.stdin.flush()
        assert outro.stdout.readline().strip() == "obtida"
        with (
            pytest.raises(ExecucaoEmUso, match="já está rodando em outro processo"),
            trava_execucao(motor, execucao_id, espera=0.3),
        ):
            pytest.fail("a trava foi obtida duas vezes")
        with trava_execucao(motor, uuid.uuid4(), espera=0):
            pass  # outra execução não é afetada

        outro.kill()
        inicio = time.monotonic()
        with trava_execucao(motor, execucao_id):
            assert time.monotonic() - inicio < 5
    finally:
        outro.kill()
        outro.communicate(timeout=10)


def test_trava_e_solta_na_saida_mesmo_com_erro(motor):
    execucao_id = uuid.uuid4()
    with pytest.raises(RuntimeError, match="original"), trava_execucao(motor, execucao_id):
        raise RuntimeError("original")
    with trava_execucao(motor, execucao_id, espera=0):
        pass


def test_queda_da_conexao_e_percebida_e_nao_esconde_o_erro_original(motor):
    execucao_id = uuid.uuid4()
    ocupadas = motor.pool.checkedout()
    with pytest.raises(RuntimeError, match="original"), trava_execucao(motor, execucao_id) as trava:
        assert trava.vale()
        assert motor.pool.checkedout() == ocupadas
        with motor.connect() as conexao:
            derrubadas = conexao.scalars(
                text("""
                    SELECT pg_terminate_backend(pid)
                    FROM pg_locks JOIN pg_database ON pg_database.oid = pg_locks.database
                    WHERE locktype = 'advisory' AND granted AND datname = current_database()
                """)
            ).all()
        assert derrubadas == [True]
        assert not trava.vale()
        assert not trava.vale()
        raise RuntimeError("original")
    with trava_execucao(motor, execucao_id):
        pass
