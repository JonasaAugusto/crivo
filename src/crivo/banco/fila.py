"""Fila de conversas no PostgreSQL e trava que dá a posse da execução a um processo.

Nenhuma função que recebe a sessão faz commit. Quem bloqueia várias linhas na mesma transação
segue sempre a ordem `tarefa`, `chamada`, `execucao`, para dois processos não se travarem.
"""

import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crivo.banco.modelos import Conversa, Lado, Tarefa
from crivo.banco.repositorio import gravar_conversa
from crivo.contratos import ResultadoConversa, Veredito
from crivo.conversa import derivar_semente

_INTERVALO_TRAVA = 0.1


class TarefaPerdida(Exception):
    """A tarefa foi devolvida, concluída ou entregue a outra tentativa."""


class ExecucaoEmUso(Exception):
    pass


@dataclass(frozen=True)
class TarefaPlanejada:
    cenario_versao_id: int
    lado: Lado
    repeticao: int
    ordem: int
    semente: int


@dataclass(frozen=True)
class TarefaRetirada:
    id: int
    execucao_id: uuid.UUID
    cenario_versao_id: int
    lado: Lado
    repeticao: int
    ordem: int
    semente: int
    tentativa: int


_COLUNAS_RETIRADA = [getattr(Tarefa, nome) for nome in TarefaRetirada.__dataclass_fields__]


def planejar_tarefas(
    versoes: Sequence[tuple[str, int]],
    *,
    semente: int,
    lados: tuple[Lado, ...],
    repeticoes: int,
) -> list[TarefaPlanejada]:
    """Ordena por repetição, cenário e lado; `versoes` traz o id do cenário e o da versão.

    Os lados de um par ficam vizinhos e recebem a mesma semente. A semente da execução sorteia
    qual deles vem primeiro, para nenhum ser sempre favorecido pela ordem.
    """
    planejadas: list[TarefaPlanejada] = []
    for repeticao in range(1, repeticoes + 1):
        for cenario_id, versao_id in versoes:
            # A repetição 1 repete a fase 1. O # não é aceito em id de cenário.
            chave = cenario_id if repeticao == 1 else f"{cenario_id}#{repeticao}"
            semente_par = derivar_semente(semente, chave)
            inverter = derivar_semente(semente, f"{cenario_id}#{repeticao}#lado") % 2
            for lado in reversed(lados) if inverter else lados:
                planejadas.append(
                    TarefaPlanejada(versao_id, lado, repeticao, len(planejadas), semente_par)
                )
    return planejadas


def criar_tarefas(
    sessao: Session, execucao_id: uuid.UUID, planejadas: Sequence[TarefaPlanejada]
) -> None:
    if planejadas:
        sessao.execute(insert(Tarefa), [{"execucao_id": execucao_id} | vars(p) for p in planejadas])


def retirar_tarefa(sessao: Session, execucao_id: uuid.UUID) -> TarefaRetirada | None:
    """Toma posse da próxima pendente, ou devolve None se não houver outra livre."""
    proxima = (
        select(Tarefa.id)
        .where(Tarefa.execucao_id == execucao_id, Tarefa.estado == "pendente")
        .order_by(Tarefa.ordem)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    linha = sessao.execute(
        update(Tarefa)
        .where(Tarefa.id == proxima)
        .values(estado="rodando", tentativa=Tarefa.tentativa + 1)
        .returning(*_COLUNAS_RETIRADA)
        .execution_options(synchronize_session=False)
    ).one_or_none()
    return None if linha is None else TarefaRetirada(*linha)


def conferir_posse(sessao: Session, tarefa: TarefaRetirada) -> None:
    """Bloqueia a tarefa até o fim da transação e confirma que esta tentativa ainda vale."""
    linha = sessao.execute(
        select(Tarefa.estado, Tarefa.tentativa).where(Tarefa.id == tarefa.id).with_for_update()
    ).one_or_none()
    if linha is None or tuple(linha) != ("rodando", tarefa.tentativa):
        raise TarefaPerdida(
            f"A tentativa {tarefa.tentativa} da tarefa {tarefa.id} não vale mais. "
            "O resultado dela não foi gravado."
        )


def concluir_tarefa(
    sessao: Session,
    tarefa: TarefaRetirada,
    resultado: ResultadoConversa,
    vereditos: list[Veredito],
) -> Conversa:
    """Grava a conversa e conclui a tarefa juntas. Lança TarefaPerdida se a posse acabou."""
    conferir_posse(sessao, tarefa)
    conversa = gravar_conversa(sessao, tarefa=tarefa, resultado=resultado, vereditos=vereditos)
    sessao.execute(
        update(Tarefa)
        .where(Tarefa.id == tarefa.id)
        .values(estado="concluida")
        .execution_options(synchronize_session=False)
    )
    return conversa


def _tornar_pendentes(sessao: Session, *filtros) -> int:
    return sessao.execute(
        update(Tarefa)
        .where(Tarefa.estado == "rodando", *filtros)
        .values(estado="pendente")
        .execution_options(synchronize_session=False)
    ).rowcount


def devolver_tarefa(sessao: Session, tarefa: TarefaRetirada) -> bool:
    """Devolve à fila para recomeçar do zero. False se esta tentativa já não tinha a posse."""
    filtros = (Tarefa.id == tarefa.id, Tarefa.tentativa == tarefa.tentativa)
    return _tornar_pendentes(sessao, *filtros) == 1


def recuperar_tarefas(sessao: Session, execucao_id: uuid.UUID) -> int:
    """Devolve à fila tudo o que ficou rodando. Só pode ser usada com a trava da execução."""
    return _tornar_pendentes(sessao, Tarefa.execucao_id == execucao_id)


class Trava:
    """Posse da execução, enquanto a conexão que a obteve estiver aberta."""

    def __init__(self, conexao: Connection) -> None:
        self._conexao = conexao
        self._perdida = False

    def vale(self) -> bool:
        """Consulta o banco. Só para a thread que obteve a trava; depois de False, é definitivo."""
        if not self._perdida:
            try:
                self._conexao.scalar(select(1))
            except SQLAlchemyError:
                self._perdida = True
        return not self._perdida


@contextmanager
def trava_execucao(
    motor: Engine, execucao_id: uuid.UUID, *, espera: float = 5.0
) -> Iterator[Trava]:
    """Garante que só um processo conduz a execução.

    A trava pertence à conexão: se o processo morrer, o PostgreSQL a solta sem esperar prazo. Se
    só a conexão cair, o processo continua vivo sem a posse; por isso, confira `vale` de tempos
    em tempos.
    """
    chave = func.hashtextextended(f"execucao:{execucao_id}", 0)
    conexao = motor.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        # Fora do pool: a conexão não ocupa vaga e é fechada de verdade no final.
        conexao.detach()
        limite = time.monotonic() + espera
        while not conexao.scalar(select(func.pg_try_advisory_lock(chave))):
            if time.monotonic() >= limite:
                raise ExecucaoEmUso(f"A execução {execucao_id} já está rodando em outro processo.")
            time.sleep(_INTERVALO_TRAVA)
        yield Trava(conexao)
    finally:
        # Se a conexão caiu, a trava já foi solta, e o erro de quem chamou é o que importa.
        with suppress(SQLAlchemyError):
            conexao.scalar(select(func.pg_advisory_unlock_all()))
        with suppress(SQLAlchemyError):
            conexao.close()
