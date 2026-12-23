"""Teto de custo por reserva: o pior caso sai do espaço livre antes de cada chamada.

Conferir o gasto depois da chamada não seria um teto, porque várias threads poderiam passar dele
juntas. Nenhuma função faz commit, e todas somam no próprio UPDATE, com a linha bloqueada. A ordem
dos bloqueios é a da fila: `tarefa`, `chamada`, `execucao`.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from crivo.banco.fila import TarefaPerdida, TarefaRetirada, conferir_posse
from crivo.banco.modelos import Chamada, Execucao, PapelChamada
from crivo.banco.repositorio import _gravavel
from crivo.contratos import Uso

_SEM_SINCRONIZAR = {"synchronize_session": False}


@dataclass(frozen=True)
class Reserva:
    chamada_id: int
    maximo: Decimal


def reservar(
    sessao: Session,
    tarefa: TarefaRetirada,
    *,
    papel: PapelChamada,
    turno: int,
    modelo: str | None,
    maximo: Decimal,
) -> Reserva | None:
    """Reserva o pior caso e registra a chamada, ou devolve None se ele não cabe agora.

    Sem teto a reserva sempre cabe, e o registro é o mesmo.
    """
    conferir_posse(sessao, tarefa)
    coube = sessao.execute(
        update(Execucao)
        .where(
            Execucao.id == tarefa.execucao_id,
            or_(
                Execucao.teto.is_(None),
                Execucao.gasto + Execucao.reservado + maximo <= Execucao.teto,
            ),
        )
        .values(reservado=Execucao.reservado + maximo)
        .execution_options(**_SEM_SINCRONIZAR)
    ).rowcount
    if not coube:
        return None
    chamada = Chamada(
        execucao_id=tarefa.execucao_id,
        tarefa_id=tarefa.id,
        tentativa=tarefa.tentativa,
        lado=tarefa.lado,
        papel=papel,
        turno=turno,
        modelo=modelo,
        estado="reservada",
        reservado=maximo,
    )
    sessao.add(chamada)
    sessao.flush()
    return Reserva(chamada.id, maximo)


def espaco_definitivamente_esgotado(
    sessao: Session, execucao_id: uuid.UUID, maximo: Decimal
) -> bool:
    """True se `maximo` não caberia nem com todas as outras reservas devolvidas."""
    return bool(
        sessao.scalar(
            select(Execucao.gasto + maximo > Execucao.teto).where(Execucao.id == execucao_id)
        )
    )


def liquidar(
    sessao: Session,
    tarefa: TarefaRetirada,
    reserva: Reserva,
    *,
    estado: Literal["concluida", "falhou"],
    uso: Uso | None,
    custo: Decimal | None,
    latencia_ms: int | None,
) -> Decimal:
    """Troca a reserva pelo valor debitado, que é devolvido.

    Custo None é desconhecido: a reserva inteira é debitada, porque o provedor pode ter cobrado.
    Lança TarefaPerdida se a chamada já foi acertada ou virou órfã. Não confere a posse da tarefa:
    a chamada foi feita, e o gasto dela conta mesmo que a conversa seja refeita.
    """
    uso = uso or Uso()
    acertada = sessao.execute(
        update(Chamada)
        .where(
            Chamada.id == reserva.chamada_id,
            Chamada.tarefa_id == tarefa.id,
            Chamada.tentativa == tarefa.tentativa,
            Chamada.estado == "reservada",
        )
        .values(
            estado=estado,
            modelo=func.coalesce(_gravavel(uso.modelo), Chamada.modelo),
            custo=custo,
            debitado=func.coalesce(custo, Chamada.reservado),
            tokens_entrada=uso.tokens_entrada,
            tokens_saida=uso.tokens_saida,
            latencia_ms=latencia_ms,
        )
        .returning(Chamada.reservado, Chamada.debitado)
        .execution_options(**_SEM_SINCRONIZAR)
    ).one_or_none()
    if acertada is None:
        raise TarefaPerdida(
            f"A chamada {reserva.chamada_id} já foi acertada ou descartada. Nada foi alterado."
        )
    _debitar(sessao, tarefa.execucao_id, acertada.reservado, acertada.debitado)
    return acertada.debitado


def absorver_orfas(sessao: Session, execucao_id: uuid.UUID, tarefa_id: int | None = None) -> int:
    """Debita por inteiro as reservas que ninguém mais vai acertar e devolve quantas eram.

    Só pode ser usada com a trava da execução, ou com `tarefa_id` por quem tem a posse da tarefa.
    """
    filtros = [Chamada.execucao_id == execucao_id, Chamada.estado == "reservada"]
    if tarefa_id is not None:
        filtros.append(Chamada.tarefa_id == tarefa_id)
    valores = sessao.scalars(
        update(Chamada)
        .where(*filtros)
        .values(estado="orfa", debitado=Chamada.reservado)
        .returning(Chamada.debitado)
        .execution_options(**_SEM_SINCRONIZAR)
    ).all()
    if valores:
        # As linhas somadas acabaram de ser alteradas por esta transação e seguem bloqueadas.
        total = sum(valores, Decimal(0))
        _debitar(sessao, execucao_id, total, total)
    return len(valores)


def _debitar(
    sessao: Session, execucao_id: uuid.UUID, reservado: Decimal, debitado: Decimal
) -> None:
    sessao.execute(
        update(Execucao)
        .where(Execucao.id == execucao_id)
        .values(reservado=Execucao.reservado - reservado, gasto=Execucao.gasto + debitado)
        .execution_options(**_SEM_SINCRONIZAR)
    )
