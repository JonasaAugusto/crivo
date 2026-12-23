"""Tabelas do Crivo."""

import uuid
from datetime import datetime
from typing import Any, Literal, get_args

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    MetaData,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from crivo.contratos import Encerramento, Papel, Resultado

EstadoExecucao = Literal["rodando", "concluida", "falhou"]


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[dict[str, Any]]: JSONB,
    }


def _um_de(coluna: str, tipo: Any) -> CheckConstraint:
    valores = ", ".join(f"'{valor}'" for valor in get_args(tipo))
    return CheckConstraint(f"{coluna} IN ({valores})", name=coluna)


class CenarioVersao(Base):
    """Conteúdo de um cenário. Um gatilho no banco impede alterar ou apagar."""

    __tablename__ = "cenario_versao"
    __table_args__ = (
        UniqueConstraint("cenario_id", "numero"),
        UniqueConstraint("cenario_id", "hash"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    cenario_id: Mapped[str]
    numero: Mapped[int]
    hash: Mapped[str]
    conteudo: Mapped[dict[str, Any]]
    criado_em: Mapped[datetime] = mapped_column(server_default=func.now())


class Execucao(Base):
    __tablename__ = "execucao"
    __table_args__ = (
        CheckConstraint("modo IN ('simulado')", name="modo"),
        _um_de("estado", EstadoExecucao),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    agente: Mapped[str]
    rotulo: Mapped[str | None]
    modo: Mapped[str] = mapped_column(default="simulado")
    semente: Mapped[int] = mapped_column(BigInteger)
    estado: Mapped[str] = mapped_column(default="rodando")
    criada_em: Mapped[datetime] = mapped_column(server_default=func.now())
    terminada_em: Mapped[datetime | None]


class Conversa(Base):
    __tablename__ = "conversa"
    __table_args__ = (
        UniqueConstraint("execucao_id", "cenario_versao_id"),
        _um_de("encerramento", Encerramento),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    execucao_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("execucao.id", ondelete="RESTRICT"))
    cenario_versao_id: Mapped[int] = mapped_column(
        ForeignKey("cenario_versao.id", ondelete="RESTRICT")
    )
    ordem: Mapped[int]
    semente: Mapped[int] = mapped_column(BigInteger)
    encerramento: Mapped[str]
    estado_final: Mapped[dict[str, Any]]
    erro: Mapped[str | None]
    criada_em: Mapped[datetime] = mapped_column(server_default=func.now())

    cenario_versao: Mapped[CenarioVersao] = relationship()
    turnos: Mapped[list["Turno"]] = relationship(order_by="Turno.ordem")
    vereditos: Mapped[list["Veredito"]] = relationship(order_by="Veredito.id")


class Turno(Base):
    __tablename__ = "turno"
    __table_args__ = (UniqueConstraint("conversa_id", "ordem"), _um_de("papel", Papel))

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    conversa_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversa.id", ondelete="RESTRICT"))
    ordem: Mapped[int]
    papel: Mapped[str]
    texto: Mapped[str]
    chamadas: Mapped[list[dict[str, Any]]]


class Veredito(Base):
    __tablename__ = "veredito"
    __table_args__ = (
        UniqueConstraint("conversa_id", "criterio_id", "avaliador_versao"),
        _um_de("resultado", Resultado),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    conversa_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversa.id", ondelete="RESTRICT"))
    criterio_id: Mapped[str]
    tipo: Mapped[str]
    avaliador_versao: Mapped[str]
    resultado: Mapped[str]
    evidencia: Mapped[str]
    criado_em: Mapped[datetime] = mapped_column(server_default=func.now())
