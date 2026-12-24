"""Rotulagem em par: a pessoa lê a conversa uma vez e responde às duas perguntas do juiz.

Um par são duas rodadas de `rotulagem.py`, uma por critério, com as mesmas conversas na mesma
ordem, para a mesma pessoa. A cegueira é a de lá: `ParCego` não tem campo para a versão do agente,
o veredito nem o que o juiz respondeu, e nada daqui os lê. Nenhuma função daqui faz commit.

A primeira rodada do par tem sempre o menor id: assim, a ordem das perguntas é fixa, e o painel não
precisa carregar o juiz para conferi-la.
"""

import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from statistics import median
from typing import TYPE_CHECKING

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased

from crivo.banco.modelos import Conversa, Execucao, RodadaRotulo, RotuloHumano, Turno
from crivo.banco.rotulagem import (
    QUANTIDADE_MAXIMA,
    ErroRotulagem,
    _conferir_apelido,
    gravar_rotulo,
    ler_item,
)
from crivo.contratos import Papel, Resultado

if TYPE_CHECKING:
    from crivo.juiz import CriterioJuiz

PAUSA = timedelta(minutes=5)  # acima disso, a pessoa parou
MINIMO_INTERVALOS = 5


@dataclass(frozen=True)
class ParCego:
    """Tudo o que a tela pode saber de uma conversa."""

    rodadas: tuple[uuid.UUID, uuid.UUID]
    ordem: int  # a partir de 1
    total: int
    perguntas: tuple[str, str]
    cliente: str
    descricao: str
    objetivo: str
    falas: tuple[tuple[Papel, str], ...]
    resultados: tuple[Resultado | None, Resultado | None]  # as respostas já dadas
    observacoes: tuple[str | None, str | None]


@dataclass(frozen=True)
class AndamentoPar:
    anotador: str
    feitos: int  # conversas com as duas respostas
    total: int
    proxima: int | None  # primeira em que falta alguma


@dataclass(frozen=True)
class Ritmo:
    usadas: int  # intervalos entre respostas que entraram na conta
    mediana_s: float | None  # nulo = ainda não medido


def criar_par(
    sessao: Session,
    execucao_id: uuid.UUID,
    *,
    criterios: "tuple[CriterioJuiz, CriterioJuiz]",
    anotador: str,
    conversas: Sequence[uuid.UUID],
) -> tuple[uuid.UUID, uuid.UUID]:
    """Grava as duas rodadas ou nenhuma. A escolha das conversas é de quem chama; a ordem, não."""
    from crivo.juiz import CRITERIOS_JUIZ

    _conferir_apelido(anotador, "O apelido de quem responde")
    if criterios != tuple(c for c in CRITERIOS_JUIZ.values() if c in criterios):
        raise ErroRotulagem("Os critérios precisam ser dois dos que o juiz usa, na ordem dele.")
    if not 1 <= len(conversas) <= QUANTIDADE_MAXIMA:
        raise ErroRotulagem(f"A quantidade de conversas deve ser de 1 a {QUANTIDADE_MAXIMA}.")
    if len(set(conversas)) != len(conversas):
        raise ErroRotulagem("Há conversa repetida na lista.")
    estado = sessao.scalar(select(Execucao.estado).where(Execucao.id == execucao_id))
    if estado is None:
        raise ErroRotulagem(f"A execução {execucao_id} não existe.")
    if estado != "concluida":
        raise ErroRotulagem(f"A execução {execucao_id} não está completa.")
    servem = sessao.scalar(
        select(func.count()).where(
            Conversa.id.in_(conversas),
            Conversa.execucao_id == execucao_id,
            Conversa.encerramento != "erro_simulador",
            select(Turno.id).where(Turno.conversa_id == Conversa.id).exists(),
        )
    )
    if servem != len(conversas):
        raise ErroRotulagem(
            f"{len(conversas) - servem} das conversas são de outra execução, não têm fala ou "
            "pararam por erro do cliente simulado. Nada foi criado."
        )

    def sorte(id_: uuid.UUID) -> bytes:
        return hashlib.sha256(f"{execucao_id}:par:{id_}".encode()).digest()

    ordenadas = sorted(conversas, key=sorte)
    primeira, segunda = sorted((uuid.uuid4(), uuid.uuid4()))
    # Se a segunda for recusada, a primeira também sai, mesmo que quem chama siga em frente.
    with sessao.begin_nested():
        for id_, criterio in zip((primeira, segunda), criterios, strict=True):
            _criar_rodada(sessao, id_, execucao_id, criterio, anotador, ordenadas)
    return primeira, segunda


def _criar_rodada(
    sessao: Session,
    id_: uuid.UUID,
    execucao_id: uuid.UUID,
    criterio: "CriterioJuiz",
    anotador: str,
    conversas: Sequence[uuid.UUID],
) -> None:
    rodada = sessao.scalar(
        insert(RodadaRotulo)
        .values(
            id=id_,
            execucao_id=execucao_id,
            criterio=criterio.id,
            pergunta=criterio.pergunta,
            anotador=anotador,
        )
        .on_conflict_do_nothing(
            index_elements=[
                RodadaRotulo.execucao_id,
                RodadaRotulo.criterio,
                RodadaRotulo.anotador,
            ]
        )
        .returning(RodadaRotulo.id)
    )
    if rodada is None:
        raise ErroRotulagem(
            f"{anotador} já tem uma rodada do critério {criterio.id} nesta execução. "
            "Nada foi criado."
        )
    sessao.execute(
        insert(RotuloHumano),
        [
            {"rodada_id": rodada, "ordem": ordem, "conversa_id": conversa}
            for ordem, conversa in enumerate(conversas, 1)
        ],
    )


def achar_pares(sessao: Session) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """As rodadas criadas juntas por `criar_par`. A de uma pergunta só nunca entra.

    As do par nascem na mesma transação e, por isso, com a mesma hora. É o que as separa de duas
    rodadas avulsas da mesma pessoa que tenham sorteado as mesmas conversas.
    """
    grupos: dict[tuple, list[uuid.UUID]] = {}
    for id_, *grupo in sessao.execute(
        select(
            RodadaRotulo.id, RodadaRotulo.execucao_id, RodadaRotulo.anotador, RodadaRotulo.criada_em
        ).order_by(RodadaRotulo.id)
    ):
        grupos.setdefault(tuple(grupo), []).append(id_)
    return [
        (ids[0], ids[1])
        for ids in grupos.values()
        if len(ids) == 2 and ler_andamento(sessao, *ids) is not None
    ]


def ler_andamento(sessao: Session, primeira: uuid.UUID, segunda: uuid.UUID) -> AndamentoPar | None:
    """Nulo se as duas rodadas não formarem par."""
    if primeira >= segunda:
        return None
    lidas = {
        rodada.id: rodada
        for rodada in sessao.execute(
            select(
                RodadaRotulo.id,
                RodadaRotulo.execucao_id,
                RodadaRotulo.anotador,
            ).where(RodadaRotulo.id.in_((primeira, segunda)))
        )
    }
    if len(lidas) != 2:
        return None
    uma, outra = lidas[primeira], lidas[segunda]
    if (uma.execucao_id, uma.anotador) != (outra.execucao_id, outra.anotador):
        return None
    diferente = sessao.scalar(
        select(RotuloHumano.ordem)
        .where(RotuloHumano.rodada_id.in_((primeira, segunda)))
        .group_by(RotuloHumano.ordem, RotuloHumano.conversa_id)
        .having(func.count() != 2)
        .limit(1)
    )
    if diferente is not None:
        return None
    a, b = aliased(RotuloHumano), aliased(RotuloHumano)
    feitos, total, proxima = sessao.execute(
        select(
            func.count().filter(and_(a.resultado.is_not(None), b.resultado.is_not(None))),
            func.count(),
            func.min(a.ordem).filter(or_(a.resultado.is_(None), b.resultado.is_(None))),
        )
        .join_from(a, b, and_(b.ordem == a.ordem, b.rodada_id == segunda))
        .where(a.rodada_id == primeira)
    ).one()
    return AndamentoPar(uma.anotador, feitos, total, proxima)


def ler_par_cego(
    sessao: Session, primeira: uuid.UUID, segunda: uuid.UUID, ordem: int
) -> ParCego | None:
    """Nulo se as rodadas não formarem par ou não tiverem essa ordem."""
    if ler_andamento(sessao, primeira, segunda) is None:
        return None
    uma, outra = ler_item(sessao, primeira, ordem), ler_item(sessao, segunda, ordem)
    if uma is None or outra is None:
        return None
    return ParCego(
        rodadas=(primeira, segunda),
        ordem=ordem,
        total=uma.total,
        perguntas=(uma.pergunta, outra.pergunta),
        cliente=uma.cliente,
        descricao=uma.descricao,
        objetivo=uma.objetivo,
        falas=uma.falas,
        resultados=(uma.resultado, outra.resultado),
        observacoes=(uma.observacao, outra.observacao),
    )


def travar_par(sessao: Session, primeira: uuid.UUID, segunda: uuid.UUID, ordem: int) -> None:
    """Quem responde a mesma conversa em outra aba espera aqui, e depois lê o que ficou."""
    sessao.execute(
        select(RotuloHumano.rodada_id)
        .where(RotuloHumano.rodada_id.in_((primeira, segunda)), RotuloHumano.ordem == ordem)
        .order_by(RotuloHumano.rodada_id)  # sempre na mesma ordem: duas abas não se travam
        .with_for_update()
    )


def gravar_par(
    sessao: Session,
    primeira: uuid.UUID,
    segunda: uuid.UUID,
    ordem: int,
    resultados: tuple[str, str],
    observacao: str,
) -> None:
    """As duas respostas ou nenhuma. A observação é sobre a conversa e fica nas duas."""
    with sessao.begin_nested():
        for rodada, resultado in zip((primeira, segunda), resultados, strict=True):
            gravar_rotulo(sessao, rodada, ordem, resultado, observacao)


def ritmo(sessao: Session, primeira: uuid.UUID) -> Ritmo:
    """Quanto a pessoa leva de uma resposta à seguinte, pela mediana. Nunca é um palpite.

    A resposta trocada tem a hora da troca, e por isso não entra: ela é a que tem hora posterior à
    de alguma conversa mais adiante. Trocar a última antes de seguir não dá para perceber.
    """
    linhas = sessao.execute(
        select(RotuloHumano.ordem, RotuloHumano.rotulado_em)
        .where(RotuloHumano.rodada_id == primeira, RotuloHumano.rotulado_em.is_not(None))
        .order_by(RotuloHumano.ordem.desc())
    )
    originais: list[tuple[int, datetime]] = []
    menor: datetime | None = None
    for ordem, quando in linhas:
        if menor is None or quando <= menor:
            menor = quando
            originais.append((ordem, quando))
    intervalos = [
        (depois - antes).total_seconds()
        for (seguinte, depois), (ordem, antes) in pairwise(originais)
        if seguinte == ordem + 1 and depois - antes <= PAUSA
    ]
    medido = len(intervalos) >= MINIMO_INTERVALOS
    return Ritmo(len(intervalos), median(intervalos) if medido else None)
