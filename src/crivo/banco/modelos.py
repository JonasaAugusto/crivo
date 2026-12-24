"""Tabelas do Crivo."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, get_args

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    MetaData,
    Numeric,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from crivo.contratos import Encerramento, Papel, Resultado

ModoExecucao = Literal["simulado", "llm"]
EstadoExecucao = Literal["rodando", "interrompida", "pausada_por_teto", "concluida", "falhou"]
EstadoTarefa = Literal["pendente", "rodando", "concluida"]
EstadoChamada = Literal["reservada", "concluida", "falhou", "orfa"]
Lado = Literal["A", "B"]
PapelChamada = Literal["agente", "simulador", "juiz"]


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
        Decimal: Numeric(20, 8),
        dict[str, Any]: JSONB,
        list[dict[str, Any]]: JSONB,
    }


def _um_de(coluna: str, tipo: Any) -> CheckConstraint:
    valores = ", ".join(f"'{valor}'" for valor in get_args(tipo))
    return CheckConstraint(f"{coluna} IN ({valores})", name=coluna)


def _minimo(coluna: str, valor: int = 0) -> CheckConstraint:
    return CheckConstraint(f"{coluna} >= {valor}", name=coluna)


def _dinheiro(coluna: str) -> CheckConstraint:
    # No PostgreSQL, NaN é maior que qualquer número e passaria só com >= 0.
    return CheckConstraint(f"{coluna} >= 0 AND {coluna} <> 'NaN'", name=coluna)


def _apelido(coluna: str) -> CheckConstraint:
    return CheckConstraint(f"{coluna} ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name=coluna)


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
        _um_de("modo", ModoExecucao),
        CheckConstraint("(simulador IS NOT NULL) = (modo = 'llm')", name="simulador"),
        _um_de("estado", EstadoExecucao),
        CheckConstraint("jsonb_typeof(regra) = 'object'", name="regra"),
        _minimo("repeticoes", 1),
        _minimo("tempo_turno_s", 1),
        _dinheiro("teto"),
        _dinheiro("gasto"),
        _dinheiro("reservado"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    rotulo: Mapped[str | None]
    modo: Mapped[str] = mapped_column(default="simulado")
    semente: Mapped[int] = mapped_column(BigInteger)
    estado: Mapped[str] = mapped_column(default="rodando")
    criada_em: Mapped[datetime] = mapped_column(server_default=func.now())
    terminada_em: Mapped[datetime | None]
    repeticoes: Mapped[int] = mapped_column(default=1)
    tempo_turno_s: Mapped[int] = mapped_column(default=60)
    teto: Mapped[Decimal | None]  # nulo = sem teto
    gasto: Mapped[Decimal] = mapped_column(default=Decimal(0))
    reservado: Mapped[Decimal] = mapped_column(default=Decimal(0))
    moeda: Mapped[str] = mapped_column(default="USD")
    # Sem none_as_null, None viraria o valor JSON null em vez de NULL.
    precos: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    motivo: Mapped[str | None]
    # Configuração do cliente por LLM. Da chave, só o nome da variável de ambiente.
    simulador: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # Regra da comparação. Nulo = criada antes da fase 4. Um gatilho no banco impede mudar.
    regra: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))

    lados: Mapped[list["ExecucaoLado"]] = relationship(order_by="ExecucaoLado.lado")


class ExecucaoLado(Base):
    """Versão do agente em teste: A sozinha, ou A e B para comparar."""

    __tablename__ = "execucao_lado"
    __table_args__ = (_um_de("lado", Lado), _minimo("max_entrada"), _minimo("max_saida"))

    execucao_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("execucao.id", ondelete="RESTRICT"), primary_key=True
    )
    lado: Mapped[str] = mapped_column(primary_key=True)
    agente: Mapped[str]
    modelo: Mapped[str | None]
    max_entrada: Mapped[int | None]
    max_saida: Mapped[int | None]
    # Agente remoto; nulo = função Python. Da chave, só o nome da variável de ambiente.
    config: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


class Tarefa(Base):
    """Item da fila: uma conversa a fazer. A tentativa identifica quem tem a posse."""

    __tablename__ = "tarefa"
    __table_args__ = (
        # A referência composta garante que o lado existe na execução.
        ForeignKeyConstraint(
            ["execucao_id", "lado"],
            ["execucao_lado.execucao_id", "execucao_lado.lado"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("execucao_id", "cenario_versao_id", "lado", "repeticao"),
        UniqueConstraint("execucao_id", "ordem"),
        Index(
            "ix_tarefa_pendentes",
            "execucao_id",
            "ordem",
            postgresql_where=text("estado = 'pendente'"),
        ),
        _um_de("lado", Lado),
        _um_de("estado", EstadoTarefa),
        _minimo("repeticao", 1),
        _minimo("ordem"),
        _minimo("tentativa"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    execucao_id: Mapped[uuid.UUID]
    cenario_versao_id: Mapped[int] = mapped_column(
        ForeignKey("cenario_versao.id", ondelete="RESTRICT")
    )
    lado: Mapped[str]
    repeticao: Mapped[int]
    ordem: Mapped[int]
    semente: Mapped[int] = mapped_column(BigInteger)
    estado: Mapped[str] = mapped_column(default="pendente")
    tentativa: Mapped[int] = mapped_column(default=0)


class Conversa(Base):
    __tablename__ = "conversa"
    __table_args__ = (
        UniqueConstraint("tarefa_id"),
        Index("ix_conversa_execucao_id", "execucao_id"),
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
    # Nulo = o agente não informa.
    estado_final: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    erro: Mapped[str | None]
    criada_em: Mapped[datetime] = mapped_column(server_default=func.now())
    tarefa_id: Mapped[int] = mapped_column(ForeignKey("tarefa.id", ondelete="RESTRICT"))
    tentativa: Mapped[int]
    # Nulo = não verificado; lista vazia = válido.
    simulador_invalido: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB(none_as_null=True)
    )

    cenario_versao: Mapped[CenarioVersao] = relationship()
    tarefa: Mapped[Tarefa] = relationship()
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
    # Nulo = o agente não informa; lista vazia = nenhuma chamada.
    chamadas: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True))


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


class LeituraSimulador(Base):
    """O que uma pessoa concluiu ao ler a conversa, para conferir a verificação automática."""

    __tablename__ = "leitura_simulador"
    __table_args__ = (UniqueConstraint("conversa_id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    conversa_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversa.id", ondelete="RESTRICT"))
    invalido: Mapped[bool]
    observacao: Mapped[str | None]
    lida_em: Mapped[datetime] = mapped_column(server_default=func.now())


class RodadaRotulo(Base):
    """Uma pergunta para uma pessoa responder às cegas. Um gatilho no banco impede mudar."""

    __tablename__ = "rodada_rotulo"
    __table_args__ = (
        UniqueConstraint("execucao_id", "criterio", "anotador"),
        _apelido("criterio"),
        CheckConstraint("pergunta <> ''", name="pergunta"),
        _apelido("anotador"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    execucao_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("execucao.id", ondelete="RESTRICT"))
    criterio: Mapped[str]
    # O texto que a pessoa leu: é a versão do critério.
    pergunta: Mapped[str]
    anotador: Mapped[str]  # apelido
    criada_em: Mapped[datetime] = mapped_column(server_default=func.now())


class RotuloHumano(Base):
    """Uma conversa da rodada. A versão do cenário é a da conversa. A escolha é imutável."""

    __tablename__ = "rotulo_humano"
    __table_args__ = (
        UniqueConstraint("rodada_id", "conversa_id"),
        _minimo("ordem", 1),
        _um_de("resultado", Resultado),
        CheckConstraint("(resultado IS NULL) = (rotulado_em IS NULL)", name="rotulado_em"),
    )

    rodada_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("rodada_rotulo.id", ondelete="RESTRICT"), primary_key=True
    )
    ordem: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    conversa_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversa.id", ondelete="RESTRICT"))
    resultado: Mapped[str | None]  # nulo = ainda sem resposta
    observacao: Mapped[str | None]
    rotulado_em: Mapped[datetime | None]


class Julgamento(Base):
    """O que uma versão do juiz por LLM respondeu. Um gatilho no banco impede mudar.

    Não é um veredito: a resposta recusada também fica, e nada daqui entra no resumo.
    """

    __tablename__ = "julgamento"
    __table_args__ = (
        UniqueConstraint("conversa_id", "criterio", "versao_juiz"),
        _apelido("criterio"),
        CheckConstraint("pergunta <> ''", name="pergunta"),
        CheckConstraint("versao_juiz <> ''", name="versao_juiz"),
        CheckConstraint("modelo <> ''", name="modelo"),
        CheckConstraint("digest_modelo ~ '^[0-9a-f]{64}$'", name="digest_modelo"),
        CheckConstraint("jsonb_typeof(configuracao) = 'object'", name="configuracao"),
        _um_de("resultado", Resultado),
        CheckConstraint("trecho <> ''", name="trecho"),
        _minimo("turno", 1),
        CheckConstraint("motivo_recusa <> ''", name="motivo_recusa"),
        CheckConstraint(
            "num_nonnulls(resultado, trecho, turno) = "
            "CASE WHEN motivo_recusa IS NULL THEN 3 ELSE 0 END",
            name="resposta",
        ),
        _minimo("tentativas"),
        _minimo("tokens_entrada"),
        _minimo("tokens_saida"),
        _minimo("latencia_ms"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    conversa_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversa.id", ondelete="RESTRICT"))
    criterio: Mapped[str]
    pergunta: Mapped[str]  # o texto exato que o juiz recebeu
    versao_juiz: Mapped[str]
    modelo: Mapped[str]
    digest_modelo: Mapped[str]
    configuracao: Mapped[dict[str, Any]]
    resultado: Mapped[str | None]  # nulo = resposta recusada
    trecho: Mapped[str | None]
    turno: Mapped[int | None]  # número da fala na conversa, desde 1
    motivo_recusa: Mapped[str | None]
    tentativas: Mapped[int]
    tokens_entrada: Mapped[int | None]
    tokens_saida: Mapped[int | None]
    latencia_ms: Mapped[int]
    criado_em: Mapped[datetime] = mapped_column(server_default=func.now())


class Chamada(Base):
    """Chamada a um modelo. Valor nulo é desconhecido, nunca zero."""

    __tablename__ = "chamada"
    __table_args__ = (
        Index("ix_chamada_execucao_id_tarefa_id", "execucao_id", "tarefa_id"),
        _um_de("lado", Lado),
        _um_de("papel", PapelChamada),
        _um_de("estado", EstadoChamada),
        _dinheiro("reservado"),
        _dinheiro("custo"),
        _dinheiro("debitado"),
        _minimo("tokens_entrada"),
        _minimo("tokens_saida"),
        _minimo("latencia_ms"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    execucao_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("execucao.id", ondelete="RESTRICT"))
    tarefa_id: Mapped[int] = mapped_column(ForeignKey("tarefa.id", ondelete="RESTRICT"))
    tentativa: Mapped[int]
    lado: Mapped[str]
    papel: Mapped[str]
    turno: Mapped[int]
    modelo: Mapped[str | None]
    estado: Mapped[str] = mapped_column(default="reservada")
    reservado: Mapped[Decimal] = mapped_column(default=Decimal(0))
    custo: Mapped[Decimal | None]
    debitado: Mapped[Decimal] = mapped_column(default=Decimal(0))
    tokens_entrada: Mapped[int | None]
    tokens_saida: Mapped[int | None]
    latencia_ms: Mapped[int | None]
    criada_em: Mapped[datetime] = mapped_column(server_default=func.now())
