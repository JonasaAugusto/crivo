"""Resumo de uma execução: andamento, critérios e uso por versão e papel."""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import get_args

from sqlalchemy import case, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from crivo.banco.modelos import (
    Chamada,
    Conversa,
    Execucao,
    ExecucaoLado,
    PapelChamada,
    Tarefa,
    Veredito,
)


@dataclass(frozen=True)
class UsoPapel:
    """Uso de um papel em um lado. `None` é desconhecido, nunca zero."""

    lado: str
    papel: str
    modelos: tuple[str, ...]
    chamadas: int
    custo: Decimal | None  # soma do que foi informado
    sem_custo: int
    debitado_sem_confirmacao: Decimal
    tokens_entrada: int | None
    tokens_saida: int | None
    sem_tokens: int  # chamadas sem a entrada, a saída ou ambas
    latencia_mediana_ms: float | None
    latencia_p95_ms: float | None


@dataclass(frozen=True)
class Resumo:
    execucao_id: uuid.UUID
    estado: str
    motivo: str | None
    rotulo: str | None
    repeticoes: int
    moeda: str
    teto: Decimal | None
    gasto: Decimal
    reservado: Decimal
    total: int
    concluidas: int
    pares: int | None  # None sem lado B
    pares_completos: int | None
    criterios: dict[str, tuple[int, int, int]]  # lado -> passaram, falharam, não avaliáveis
    agentes: dict[str, str]
    papeis: tuple[UsoPapel, ...]


def resumir(sessao: Session, execucao_id: uuid.UUID) -> Resumo | None:
    """Devolve o resumo, ou None se a execução não existe.

    Exige uma sessão sem transação aberta: abre e encerra a sua, para todas as consultas verem
    o mesmo instante de uma execução em andamento.
    """
    with sessao.begin():
        sessao.connection(
            execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}
        )
        execucao = sessao.execute(
            select(
                Execucao.estado,
                Execucao.motivo,
                Execucao.rotulo,
                Execucao.repeticoes,
                Execucao.moeda,
                Execucao.teto,
                Execucao.gasto,
                Execucao.reservado,
            ).where(Execucao.id == execucao_id)
        ).one_or_none()
        if execucao is None:
            return None
        agentes = {
            lado: agente
            for lado, agente in sessao.execute(
                select(ExecucaoLado.lado, ExecucaoLado.agente)
                .where(ExecucaoLado.execucao_id == execucao_id)
                .order_by(ExecucaoLado.lado)
            )
        }
        total, concluidas = sessao.execute(
            select(func.count(), func.count().filter(Tarefa.estado == "concluida")).where(
                Tarefa.execucao_id == execucao_id
            )
        ).one()
        pares, completos = _contar_pares(sessao, execucao_id) if "B" in agentes else (None, None)
        return Resumo(
            execucao_id=execucao_id,
            **execucao._mapping,
            total=total,
            concluidas=concluidas,
            pares=pares,
            pares_completos=completos,
            criterios=dict.fromkeys(agentes, (0, 0, 0)) | _contar_criterios(sessao, execucao_id),
            agentes=agentes,
            papeis=_medir_papeis(sessao, execucao_id),
        )


def _contar_pares(sessao: Session, execucao_id: uuid.UUID) -> tuple[int, int]:
    """Um par é o mesmo cenário e a mesma repetição nos dois lados."""
    par = (
        select(func.count().filter(Tarefa.estado == "concluida").label("concluidas"))
        .where(Tarefa.execucao_id == execucao_id)
        .group_by(Tarefa.cenario_versao_id, Tarefa.repeticao)
        .subquery()
    )
    pares, completos = sessao.execute(
        select(func.count(), func.count().filter(par.c.concluidas == 2)).select_from(par)
    ).one()
    return pares, completos


def _contar_criterios(sessao: Session, execucao_id: uuid.UUID) -> dict[str, tuple[int, int, int]]:
    # Se um critério foi avaliado por mais de uma versão do avaliador, vale o último veredito.
    ultimo = (
        select(Tarefa.lado, Veredito.resultado)
        .join(Conversa, Conversa.id == Veredito.conversa_id)
        .join(Tarefa, Tarefa.id == Conversa.tarefa_id)
        .where(Tarefa.execucao_id == execucao_id, Tarefa.estado == "concluida")
        .ext(distinct_on(Veredito.conversa_id, Veredito.criterio_id))
        .order_by(Veredito.conversa_id, Veredito.criterio_id, Veredito.id.desc())
        .subquery()
    )
    linhas = sessao.execute(
        select(
            ultimo.c.lado,
            func.count().filter(ultimo.c.resultado == "passou"),
            func.count().filter(ultimo.c.resultado == "falhou"),
            func.count().filter(ultimo.c.resultado == "nao_avaliavel"),
        ).group_by(ultimo.c.lado)
    )
    return {lado: (passaram, falharam, nao) for lado, passaram, falharam, nao in linhas}


def _medir_papeis(sessao: Session, execucao_id: uuid.UUID) -> tuple[UsoPapel, ...]:
    """Inclui as chamadas de tentativas interrompidas, porque também foram gastas."""

    def latencia(fracao: float):
        return (
            func.percentile_cont(fracao)
            .within_group(Chamada.latencia_ms)
            .filter(Chamada.estado == "concluida")
        )

    # sum() sem COALESCE: devolve NULL quando nenhuma chamada informou o valor.
    linhas = sessao.execute(
        select(
            Chamada.lado,
            Chamada.papel,
            func.array_agg(Chamada.modelo.distinct())
            .filter(Chamada.modelo.is_not(None))
            .label("modelos"),
            func.count().label("chamadas"),
            func.sum(Chamada.custo).label("custo"),
            func.count().filter(Chamada.custo.is_(None)).label("sem_custo"),
            func.sum(case((Chamada.custo.is_(None), Chamada.debitado), else_=0)).label(
                "debitado_sem_confirmacao"
            ),
            func.sum(Chamada.tokens_entrada).label("tokens_entrada"),
            func.sum(Chamada.tokens_saida).label("tokens_saida"),
            func.count()
            .filter(or_(Chamada.tokens_entrada.is_(None), Chamada.tokens_saida.is_(None)))
            .label("sem_tokens"),
            latencia(0.5).label("latencia_mediana_ms"),
            latencia(0.95).label("latencia_p95_ms"),
        )
        .where(Chamada.execucao_id == execucao_id)
        .group_by(Chamada.lado, Chamada.papel)
    )
    ordem = get_args(PapelChamada)
    usos = [
        UsoPapel(**dict(linha._mapping) | {"modelos": tuple(sorted(linha.modelos or ()))})
        for linha in linhas
    ]
    return tuple(sorted(usos, key=lambda uso: (uso.lado, ordem.index(uso.papel))))
