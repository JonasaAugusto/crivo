"""Rotulagem às cegas: uma pessoa responde a uma pergunta sobre cada conversa de uma rodada.

A cegueira está no tipo: `ItemCego` não tem campo para a versão do agente, o veredito nem a marca
automática, e as consultas daqui não leem vereditos. Limite: se o próprio agente disser a versão
em uma fala, o texto mostra. Nenhuma função daqui faz commit.
"""

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from itertools import chain, islice, zip_longest
from typing import get_args

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from crivo.banco.leitura import _limpar
from crivo.banco.modelos import (
    CenarioVersao,
    Conversa,
    Execucao,
    RodadaRotulo,
    RotuloHumano,
    Tarefa,
    Turno,
)
from crivo.cenarios import Cenario
from crivo.contratos import Papel, Resultado
from crivo.dados_pessoais import mascarar_texto

QUANTIDADE_MAXIMA = 200
OBSERVACAO_MAXIMA = 1000
PERGUNTA_MAXIMA = 500
APELIDO_MAXIMO = 40
_APELIDO = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


class ErroRotulagem(Exception):
    """A rodada não pode ser criada ou a resposta não pode ser gravada."""


@dataclass(frozen=True)
class Rodada:
    id: uuid.UUID
    criterio: str
    pergunta: str
    anotador: str
    criada_em: datetime
    feitos: int
    total: int
    proxima: int | None  # primeira sem resposta


@dataclass(frozen=True)
class ItemCego:
    """Tudo o que a tela pode saber de uma conversa."""

    rodada: uuid.UUID
    ordem: int  # a partir de 1
    total: int
    pergunta: str
    cliente: str
    descricao: str
    objetivo: str
    falas: tuple[tuple[Papel, str], ...]
    resultado: Resultado | None  # a resposta já dada
    observacao: str | None


def criar_rodada(
    sessao: Session,
    execucao_id: uuid.UUID,
    *,
    criterio: str,
    pergunta: str,
    anotador: str,
    quantidade: int = 20,
) -> uuid.UUID:
    """Grava a pergunta, quem responde e a escolha das conversas, já em ordem."""
    _conferir_apelido(criterio, "O critério")
    _conferir_apelido(anotador, "O apelido de quem responde")
    pergunta = _limpar(pergunta).strip()
    if not pergunta:
        raise ErroRotulagem("Escreva a pergunta.")
    if len(pergunta) > PERGUNTA_MAXIMA:
        raise ErroRotulagem(f"A pergunta deve ter até {PERGUNTA_MAXIMA} caracteres.")
    if not 1 <= quantidade <= QUANTIDADE_MAXIMA:
        raise ErroRotulagem(f"A quantidade de conversas deve ser de 1 a {QUANTIDADE_MAXIMA}.")
    estado = sessao.scalar(select(Execucao.estado).where(Execucao.id == execucao_id))
    if estado is None:
        raise ErroRotulagem(f"A execução {execucao_id} não existe.")
    if estado != "concluida":
        raise ErroRotulagem(f"A execução {execucao_id} não está completa.")
    escolhidas = _sortear(sessao, execucao_id, criterio, quantidade)
    if not escolhidas:
        raise ErroRotulagem(f"A execução {execucao_id} não tem conversa para rotular.")
    # Se outra pessoa estiver criando a mesma rodada, o banco espera por ela antes de responder.
    rodada = sessao.scalar(
        insert(RodadaRotulo)
        .values(
            id=uuid.uuid4(),
            execucao_id=execucao_id,
            criterio=criterio,
            pergunta=mascarar_texto(pergunta),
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
            f"{anotador} já tem uma rodada do critério {criterio} nesta execução. Continue nela."
        )
    sessao.execute(
        insert(RotuloHumano),
        [
            {"rodada_id": rodada, "ordem": ordem, "conversa_id": conversa}
            for ordem, conversa in enumerate(escolhidas, 1)
        ],
    )
    return rodada


def _conferir_apelido(valor: str, nome: str) -> None:
    if (
        len(valor) > APELIDO_MAXIMO
        or not _APELIDO.fullmatch(valor)
        or mascarar_texto(valor) != valor  # CPF ou telefone também são só números e hífen
    ):
        raise ErroRotulagem(
            f"{nome} deve ter só letras minúsculas sem acento, números e hífen, até "
            f"{APELIDO_MAXIMO} caracteres, sem dado pessoal."
        )


def _sortear(
    sessao: Session, execucao_id: uuid.UUID, criterio: str, quantidade: int
) -> list[uuid.UUID]:
    """Equilibra as versões e embaralha. Quem responde não entra na conta: a escolha é a mesma."""
    linhas = sessao.execute(
        select(Conversa.id, Tarefa.lado)
        .join(Tarefa, Tarefa.id == Conversa.tarefa_id)
        .where(
            Conversa.execucao_id == execucao_id,
            Conversa.encerramento != "erro_simulador",
            select(Turno.id).where(Turno.conversa_id == Conversa.id).exists(),
        )
    )

    def sorte(id_: uuid.UUID) -> bytes:
        return hashlib.sha256(f"{execucao_id}:{criterio}:{id_}".encode()).digest()

    lados: dict[str, list[uuid.UUID]] = {}
    for id_, lado in sorted(linhas, key=lambda linha: sorte(linha.id)):
        lados.setdefault(lado, []).append(id_)
    # Uma de cada versão por vez. Quando uma acaba, a outra completa.
    alternadas = (id_ for id_ in chain(*zip_longest(*lados.values())) if id_ is not None)
    return sorted(islice(alternadas, quantidade), key=sorte)


def listar_rodadas(sessao: Session) -> list[Rodada]:
    """Da mais nova para a mais antiga."""
    linhas = sessao.execute(
        select(
            RodadaRotulo.id,
            RodadaRotulo.criterio,
            RodadaRotulo.pergunta,
            RodadaRotulo.anotador,
            RodadaRotulo.criada_em,
            func.count(RotuloHumano.resultado).label("feitos"),
            func.count().label("total"),
            func.min(RotuloHumano.ordem).filter(RotuloHumano.resultado.is_(None)).label("proxima"),
        )
        .join(RotuloHumano, RotuloHumano.rodada_id == RodadaRotulo.id)
        .group_by(RodadaRotulo.id)
        .order_by(RodadaRotulo.criada_em.desc(), RodadaRotulo.id)
    )
    return [Rodada(**linha._mapping) for linha in linhas]


def ler_item(sessao: Session, rodada: uuid.UUID, ordem: int) -> ItemCego | None:
    """Nulo se a rodada não existir ou não tiver essa ordem."""
    if not 1 <= ordem <= QUANTIDADE_MAXIMA:
        return None
    total = select(func.count()).where(RotuloHumano.rodada_id == rodada).scalar_subquery()
    linha = sessao.execute(
        select(
            RodadaRotulo.pergunta,
            RotuloHumano.conversa_id,
            RotuloHumano.resultado,
            RotuloHumano.observacao,
            CenarioVersao.conteudo,
            total.label("total"),
        )
        .join(RodadaRotulo, RodadaRotulo.id == RotuloHumano.rodada_id)
        .join(Conversa, Conversa.id == RotuloHumano.conversa_id)
        .join(CenarioVersao, CenarioVersao.id == Conversa.cenario_versao_id)
        .where(RotuloHumano.rodada_id == rodada, RotuloHumano.ordem == ordem)
    ).one_or_none()
    if linha is None:
        return None
    falas = sessao.execute(
        select(Turno.papel, Turno.texto)
        .where(Turno.conversa_id == linha.conversa_id)
        .order_by(Turno.ordem)
    )
    cenario = Cenario.model_validate(linha.conteudo)
    return ItemCego(
        rodada=rodada,
        ordem=ordem,
        total=linha.total,
        pergunta=linha.pergunta,
        cliente=cenario.persona.nome,
        descricao=cenario.persona.descricao,
        objetivo=cenario.objetivo,
        falas=tuple((papel, texto) for papel, texto in falas),
        resultado=linha.resultado,
        observacao=linha.observacao,
    )


def gravar_rotulo(
    sessao: Session, rodada: uuid.UUID, ordem: int, resultado: str, observacao: str
) -> None:
    """Responder de novo troca a resposta, a observação e a data. Vale a última gravada."""
    if resultado not in get_args(Resultado):
        raise ErroRotulagem("Escolha uma das três respostas.")
    # Limpar antes: um caractere invisível no meio de um dado o esconderia da máscara.
    observacao = _limpar(observacao).strip()
    if len(observacao) > OBSERVACAO_MAXIMA:
        raise ErroRotulagem(f"A observação deve ter até {OBSERVACAO_MAXIMA} caracteres.")
    gravada = None
    if 1 <= ordem <= QUANTIDADE_MAXIMA:
        gravada = sessao.scalar(
            update(RotuloHumano)
            .where(RotuloHumano.rodada_id == rodada, RotuloHumano.ordem == ordem)
            .values(
                resultado=resultado,
                observacao=mascarar_texto(observacao) or None,
                # A hora da gravação, e não a do início da transação.
                rotulado_em=func.clock_timestamp(),
            )
            .returning(RotuloHumano.ordem)
        )
    if gravada is None:
        raise ErroRotulagem(f"A rodada não existe ou não tem a conversa {ordem}.")
