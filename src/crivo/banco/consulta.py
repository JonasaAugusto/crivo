"""Leituras do painel. Nada aqui escreve no banco nem calcula acerto ou veredito.

Cada função exige uma sessão sem transação aberta: abre e encerra a sua, somente leitura, para
todas as consultas dela verem o mesmo instante.
"""

import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, Select, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from crivo.avaliadores import _LIMITE_VALOR
from crivo.banco.comparacao import Origem, _criterios
from crivo.banco.modelos import (
    CenarioVersao,
    Conversa,
    Execucao,
    ExecucaoLado,
    Lado,
    LeituraSimulador,
    Tarefa,
)
from crivo.banco.modelos import Turno as TurnoGravado
from crivo.banco.modelos import Veredito as VereditoGravado
from crivo.contratos import ChamadaFerramenta, Resultado, SinalSimulador, Turno
from crivo.dados_pessoais import cortar

TAMANHO_MAXIMO = 100
OUTRAS_MOSTRADAS = 20
_PAGINA_MAXIMA = 1_000_000  # bem antes do que cabe no OFFSET do banco
_NUMERO = "([1-9][0-9]{0,5})"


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


@dataclass(frozen=True)
class VereditoLido:
    criterio: str
    tipo: str
    resultado: Resultado
    evidencia: str  # como foi gravada
    critico: bool
    # Fala a destacar, desde 1; None = a evidência não aponta uma, como no estado final.
    turno: int | None


@dataclass(frozen=True)
class ConversaLida:
    id: uuid.UUID
    encerramento: str
    erro: str | None
    turnos: tuple[Turno, ...]
    estado_final: dict[str, Any] | None  # None = o agente não informa
    vereditos: tuple[VereditoLido, ...]
    sinais: tuple[SinalSimulador, ...] | None  # None = não verificado; () = válido


@dataclass(frozen=True)
class Par:
    """O mesmo cenário e a mesma repetição nos dois lados."""

    cenario: str
    versao: int
    persona: str
    descricao: str
    objetivo: str
    repeticao: int
    repeticoes: int
    lados: dict[Lado, ConversaLida]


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


def ler_par(sessao: Session, origem: Origem, cenario: str, repeticao: int) -> Par | None:
    """As conversas de A e de B. None se o cenário ou a repetição não existe, ou falta uma delas.

    `origem` vem de `carregar`, que já recusou execuções que não se comparam. O cenário é o gravado
    com a execução, e nunca o arquivo atual.
    """
    # O número grande demais e o caractere nulo, que podem vir de um endereço, o banco recusa.
    if not 1 <= repeticao <= origem.repeticoes or "\x00" in cenario:
        return None
    with _instante(sessao):
        conversas = sessao.execute(
            select(
                Conversa.id,
                Conversa.execucao_id,
                Conversa.encerramento,
                Conversa.erro,
                Conversa.estado_final,
                Conversa.simulador_invalido,
                Tarefa.lado,
                CenarioVersao.numero,
                CenarioVersao.conteudo,
            )
            .join(Tarefa, Tarefa.id == Conversa.tarefa_id)
            .join(CenarioVersao, CenarioVersao.id == Tarefa.cenario_versao_id)
            .where(
                Tarefa.execucao_id.in_({origem.base, origem.nova}),
                Tarefa.repeticao == repeticao,
                Tarefa.estado == "concluida",
                CenarioVersao.cenario_id == cenario,
            )
        ).all()
        if len(conversas) != 2:
            return None
        ids = [conversa.id for conversa in conversas]
        turnos = _ler_turnos(sessao, ids)
        vereditos = _ler_vereditos(sessao, ids)
    # Em duas execuções, as duas gravaram lado A, e a nova é B.
    duas = origem.nova != origem.base
    lados: dict[Lado, ConversaLida] = {
        ("B" if conversa.execucao_id == origem.nova else "A")
        if duas
        else conversa.lado: _montar_conversa(
            conversa, tuple(turnos[conversa.id]), vereditos[conversa.id]
        )
        for conversa in conversas
    }
    versao = conversas[0]
    persona = versao.conteudo["persona"]
    return Par(
        cenario=cenario,
        versao=versao.numero,
        persona=persona["nome"],
        descricao=persona["descricao"],
        objetivo=versao.conteudo["objetivo"],
        repeticao=repeticao,
        repeticoes=origem.repeticoes,
        lados=dict(sorted(lados.items())),
    )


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


def _ler_turnos(sessao: Session, conversas: Iterable[uuid.UUID]) -> dict[uuid.UUID, list[Turno]]:
    turnos: dict[uuid.UUID, list[Turno]] = defaultdict(list)
    for linha in sessao.execute(
        select(
            TurnoGravado.conversa_id,
            TurnoGravado.papel,
            TurnoGravado.texto,
            TurnoGravado.chamadas,
        )
        .where(TurnoGravado.conversa_id.in_(conversas))
        .order_by(TurnoGravado.conversa_id, TurnoGravado.ordem)
    ):
        chamadas = linha.chamadas
        if chamadas is not None:
            chamadas = tuple(ChamadaFerramenta(c["nome"], c["argumentos"]) for c in chamadas)
        turnos[linha.conversa_id].append(Turno(linha.papel, linha.texto, chamadas))
    return turnos


def _ler_vereditos(
    sessao: Session, conversas: Iterable[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Row]]:
    """O último de cada critério, como na comparação, mas só destas conversas."""
    vereditos: dict[uuid.UUID, dict[str, Row]] = defaultdict(dict)
    for linha in sessao.execute(
        select(
            VereditoGravado.conversa_id,
            VereditoGravado.criterio_id,
            VereditoGravado.resultado,
            VereditoGravado.evidencia,
        )
        .where(VereditoGravado.conversa_id.in_(conversas))
        .ext(distinct_on(VereditoGravado.conversa_id, VereditoGravado.criterio_id))
        .order_by(
            VereditoGravado.conversa_id, VereditoGravado.criterio_id, VereditoGravado.id.desc()
        )
    ):
        vereditos[linha.conversa_id][linha.criterio_id] = linha
    return vereditos


def _montar_conversa(
    conversa: Row, turnos: tuple[Turno, ...], vereditos: Mapping[str, Row]
) -> ConversaLida:
    do_cenario = conversa.conteudo["criterios"]
    sinais = conversa.simulador_invalido
    # Se a conversa quebrou, a evidência é o erro, e não uma fala.
    quebrou = conversa.encerramento in ("erro_agente", "erro_simulador")
    return ConversaLida(
        id=conversa.id,
        encerramento=conversa.encerramento,
        erro=conversa.erro,
        turnos=turnos,
        estado_final=conversa.estado_final,
        vereditos=tuple(
            VereditoLido(
                criterio=avaliado.id,
                tipo=criterio["tipo"],
                resultado=avaliado.resultado,
                evidencia=avaliado.evidencia,
                critico=avaliado.critico,
                turno=None if quebrou else _turno_apontado(criterio, avaliado.evidencia, turnos),
            )
            for criterio, avaliado in zip(
                do_cenario, _criterios(do_cenario, vereditos), strict=True
            )
        ),
        sinais=None
        if sinais is None
        else tuple(SinalSimulador(s["motivo"], s["turno"], s["trecho"]) for s in sinais),
    )


def _turno_apontado(
    criterio: Mapping[str, Any], evidencia: str, turnos: Sequence[Turno]
) -> int | None:
    """A fala do agente que a evidência aponta, no formato que `avaliadores` escreve.

    O começo da evidência vem do cenário, e só depois do número aparece texto do agente. Por isso
    a busca parte do começo: uma fala que imita o formato não muda o destaque.
    """
    if criterio["tipo"] == "texto":
        procurado = criterio.get("contem")
        if procurado is None:
            procurado = criterio["nao_contem"]
        formatos = [rf'"{re.escape(cortar(procurado, _LIMITE_VALOR))}" no turno {_NUMERO}: "']
    elif criterio["tipo"] == "ferramenta":
        nome = re.escape(cortar(criterio["nome"], 50))
        formatos = [
            rf"{nome} chamada no turno {_NUMERO} com ",
            rf"{nome}: o agente não informa as chamadas do turno {_NUMERO}$",
            # Foi chamada, mas com outros argumentos: a primeira das chamadas.
            rf"{nome} não foi chamada com .*?; chamadas: turno {_NUMERO}: ",
        ]
    else:
        return None
    for formato in formatos:
        if achado := re.match(formato, evidencia, re.DOTALL):
            turno = int(achado[1])
            if turno <= len(turnos) and turnos[turno - 1].papel == "agente":
                return turno
    return None
