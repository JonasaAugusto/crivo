"""Leituras do painel. Nada aqui escreve no banco nem calcula acerto ou veredito.

Cada função exige uma sessão sem transação aberta: abre e encerra a sua, somente leitura, para
todas as consultas dela verem o mesmo instante.
"""

import uuid
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Row, Select, func, select
from sqlalchemy.orm import Session

from crivo.banco.modelos import Conversa, Execucao, ExecucaoLado, Lado, LeituraSimulador, Tarefa

TAMANHO_MAXIMO = 100
OUTRAS_MOSTRADAS = 20
_PAGINA_MAXIMA = 1_000_000  # bem antes do que cabe no OFFSET do banco


@dataclass(frozen=True)
class ExecucaoListada:
    id: uuid.UUID
    rotulo: str | None
    modo: str
    estado: str
    motivo: str | None
    criada_em: datetime
    terminada_em: datetime | None
    ultima_conversa_em: datetime | None
    agentes: dict[Lado, str]
    repeticoes: int
    total: int
    concluidas: int

    @property
    def completa(self) -> bool:
        return self.estado == "concluida" and 0 < self.total == self.concluidas


def listar_execucoes(
    sessao: Session, pagina: int = 1, tamanho: int = 50
) -> tuple[list[ExecucaoListada], bool]:
    """Da mais nova para a mais antiga, e se há outra página. Fora do intervalo, vem vazia."""
    if not 1 <= tamanho <= TAMANHO_MAXIMO:
        raise ValueError(f"O tamanho da página vai de 1 a {TAMANHO_MAXIMO}: {tamanho}")
    if not 1 <= pagina <= _PAGINA_MAXIMA:
        return [], False
    # Uma a mais, só para saber se a lista continua.
    consulta = _execucoes().offset((pagina - 1) * tamanho).limit(tamanho + 1)
    with _instante(sessao):
        linhas = sessao.execute(consulta).all()
        return _completar(sessao, linhas[:tamanho]), len(linhas) > tamanho


def ler_execucao(sessao: Session, id: uuid.UUID) -> ExecucaoListada | None:
    with _instante(sessao):
        lidas = _completar(sessao, sessao.execute(_execucoes().where(Execucao.id == id)).all())
    return lidas[0] if lidas else None


def outras_para_comparar(sessao: Session, id: uuid.UUID) -> list[ExecucaoListada]:
    """As mais novas que podem ser a segunda de uma comparação.

    Só confere o que é barato. Quem diz se as duas se comparam mesmo é `carregar`.
    """
    tem_b = select(ExecucaoLado.lado).where(ExecucaoLado.lado == "B")
    da_fila = select(Tarefa.id).where(Tarefa.execucao_id == Execucao.id)
    # Vazio se a própria não existe ou já tem A e B, e por isso não se junta a outra.
    modo = (
        select(Execucao.modo)
        .where(Execucao.id == id, ~tem_b.where(ExecucaoLado.execucao_id == id).exists())
        .scalar_subquery()
    )
    consulta = (
        _execucoes()
        .where(
            Execucao.id != id,
            Execucao.modo == modo,
            Execucao.estado == "concluida",
            ~tem_b.where(ExecucaoLado.execucao_id == Execucao.id).exists(),
            da_fila.exists(),
            ~da_fila.where(Tarefa.estado != "concluida").exists(),
        )
        .limit(OUTRAS_MOSTRADAS)
    )
    with _instante(sessao):
        return _completar(sessao, sessao.execute(consulta).all())


def leitura_pendente(sessao: Session, ids: Iterable[uuid.UUID]) -> bool:
    """Se alguma das execuções é com LLM e ninguém leu nenhuma conversa dela.

    Enquanto for verdade, a tela não mostra resultado: quem vai ler seria influenciado por ele.
    """
    lida = (
        select(LeituraSimulador.id)
        .join(Conversa, Conversa.id == LeituraSimulador.conversa_id)
        .where(Conversa.execucao_id == Execucao.id)
    )
    pendentes = select(Execucao.id).where(
        Execucao.id.in_(list(ids)), Execucao.modo == "llm", ~lida.exists()
    )
    with _instante(sessao):
        return bool(sessao.scalar(select(pendentes.exists())))


@contextmanager
def _instante(sessao: Session) -> Iterator[None]:
    with sessao.begin():
        sessao.connection(
            execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}
        )
        yield


def _execucoes() -> Select:
    return select(
        Execucao.id,
        Execucao.rotulo,
        Execucao.modo,
        Execucao.estado,
        Execucao.motivo,
        Execucao.criada_em,
        Execucao.terminada_em,
        Execucao.repeticoes,
    ).order_by(Execucao.criada_em.desc(), Execucao.id.desc())


def _completar(sessao: Session, linhas: Sequence[Row]) -> list[ExecucaoListada]:
    """Junta agentes e andamento com três consultas, sejam quantas forem as linhas."""
    ids = [linha.id for linha in linhas]
    if not ids:
        return []
    agentes: dict[uuid.UUID, dict[Lado, str]] = {id_: {} for id_ in ids}
    for lado in sessao.execute(
        select(ExecucaoLado.execucao_id, ExecucaoLado.lado, ExecucaoLado.agente)
        .where(ExecucaoLado.execucao_id.in_(ids))
        .order_by(ExecucaoLado.lado)
    ):
        agentes[lado.execucao_id][lado.lado] = lado.agente
    andamento = {
        execucao: (total, concluidas)
        for execucao, total, concluidas in sessao.execute(
            select(
                Tarefa.execucao_id,
                func.count(),
                func.count().filter(Tarefa.estado == "concluida"),
            )
            .where(Tarefa.execucao_id.in_(ids))
            .group_by(Tarefa.execucao_id)
        )
    }
    ultimas = {
        execucao: ultima
        for execucao, ultima in sessao.execute(
            select(Conversa.execucao_id, func.max(Conversa.criada_em))
            .where(Conversa.execucao_id.in_(ids))
            .group_by(Conversa.execucao_id)
        )
    }
    listadas = []
    for linha in linhas:
        total, concluidas = andamento.get(linha.id, (0, 0))
        listadas.append(
            ExecucaoListada(
                **linha._mapping,
                ultima_conversa_em=ultimas.get(linha.id),
                agentes=agentes[linha.id],
                total=total,
                concluidas=concluidas,
            )
        )
    return listadas
