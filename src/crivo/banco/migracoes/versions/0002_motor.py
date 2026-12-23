"""Fila de tarefas, lados A e B, repetições e registro de custo das chamadas."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

DINHEIRO = sa.Numeric(20, 8)


def _id_sequencial() -> sa.Column:
    return sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True)


def _referencia(coluna: str, tipo: sa.types.TypeEngine, alvo: str, **extra: bool) -> sa.Column:
    return sa.Column(
        coluna, tipo, sa.ForeignKey(alvo, ondelete="RESTRICT"), nullable=False, **extra
    )


def _minimo(coluna: str, valor: int = 0) -> sa.CheckConstraint:
    return sa.CheckConstraint(f"{coluna} >= {valor}", name=coluna)


def _regra_dinheiro(coluna: str) -> str:
    return f"{coluna} >= 0 AND {coluna} <> 'NaN'"


def _dinheiro(coluna: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(_regra_dinheiro(coluna), name=coluna)


def _lado() -> sa.CheckConstraint:
    return sa.CheckConstraint("lado IN ('A', 'B')", name="lado")


def upgrade() -> None:
    # Impede que um processo da versão anterior grave no meio da conversão.
    op.execute("LOCK TABLE execucao, conversa IN ACCESS EXCLUSIVE MODE")

    op.create_table(
        "execucao_lado",
        _referencia("execucao_id", sa.Uuid(), "execucao.id", primary_key=True),
        sa.Column("lado", sa.String, primary_key=True),
        sa.Column("agente", sa.String, nullable=False),
        sa.Column("modelo", sa.String),
        sa.Column("max_entrada", sa.Integer),
        sa.Column("max_saida", sa.Integer),
        _lado(),
        _minimo("max_entrada"),
        _minimo("max_saida"),
    )
    op.create_table(
        "tarefa",
        _id_sequencial(),
        sa.Column("execucao_id", sa.Uuid, nullable=False),
        _referencia("cenario_versao_id", sa.BigInteger(), "cenario_versao.id"),
        sa.Column("lado", sa.String, nullable=False),
        sa.Column("repeticao", sa.Integer, nullable=False),
        sa.Column("ordem", sa.Integer, nullable=False),
        sa.Column("semente", sa.BigInteger, nullable=False),
        sa.Column("estado", sa.String, nullable=False),
        sa.Column("tentativa", sa.Integer, nullable=False),
        sa.ForeignKeyConstraint(
            ["execucao_id", "lado"],
            ["execucao_lado.execucao_id", "execucao_lado.lado"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("execucao_id", "cenario_versao_id", "lado", "repeticao"),
        sa.UniqueConstraint("execucao_id", "ordem"),
        _lado(),
        sa.CheckConstraint("estado IN ('pendente', 'rodando', 'concluida')", name="estado"),
        _minimo("repeticao", 1),
        _minimo("ordem"),
        _minimo("tentativa"),
    )
    op.create_index(
        "ix_tarefa_pendentes",
        "tarefa",
        ["execucao_id", "ordem"],
        postgresql_where=sa.text("estado = 'pendente'"),
    )
    op.create_table(
        "chamada",
        _id_sequencial(),
        _referencia("execucao_id", sa.Uuid(), "execucao.id"),
        _referencia("tarefa_id", sa.BigInteger(), "tarefa.id"),
        sa.Column("tentativa", sa.Integer, nullable=False),
        sa.Column("lado", sa.String, nullable=False),
        sa.Column("papel", sa.String, nullable=False),
        sa.Column("turno", sa.Integer, nullable=False),
        sa.Column("modelo", sa.String),
        sa.Column("estado", sa.String, nullable=False),
        sa.Column("reservado", DINHEIRO, nullable=False),
        sa.Column("custo", DINHEIRO),
        sa.Column("debitado", DINHEIRO, nullable=False),
        sa.Column("tokens_entrada", sa.Integer),
        sa.Column("tokens_saida", sa.Integer),
        sa.Column("latencia_ms", sa.Integer),
        sa.Column(
            "criada_em",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        _lado(),
        sa.CheckConstraint("papel IN ('agente', 'simulador', 'juiz')", name="papel"),
        sa.CheckConstraint("estado IN ('reservada', 'concluida', 'falhou', 'orfa')", name="estado"),
        _dinheiro("reservado"),
        _dinheiro("custo"),
        _dinheiro("debitado"),
        _minimo("tokens_entrada"),
        _minimo("tokens_saida"),
        _minimo("latencia_ms"),
    )
    op.create_index("ix_chamada_execucao_id_tarefa_id", "chamada", ["execucao_id", "tarefa_id"])

    # Execuções: o agente vira o lado A.
    op.execute("""
        INSERT INTO execucao_lado (execucao_id, lado, agente)
        SELECT id, 'A', agente FROM execucao
    """)
    op.drop_column("execucao", "agente")
    # O valor padrão só preenche as linhas antigas; depois, quem grava informa tudo.
    for nome, tipo, padrao in (
        ("repeticoes", sa.Integer(), "1"),
        ("tempo_turno_s", sa.Integer(), "60"),
        ("gasto", DINHEIRO, "0"),
        ("reservado", DINHEIRO, "0"),
        ("moeda", sa.String(), "USD"),
    ):
        op.add_column("execucao", sa.Column(nome, tipo, server_default=padrao, nullable=False))
        op.alter_column("execucao", nome, server_default=None)
    op.add_column("execucao", sa.Column("teto", DINHEIRO))
    op.add_column("execucao", sa.Column("precos", JSONB))
    op.add_column("execucao", sa.Column("motivo", sa.String))
    op.create_check_constraint("repeticoes", "execucao", "repeticoes >= 1")
    op.create_check_constraint("tempo_turno_s", "execucao", "tempo_turno_s >= 1")
    for coluna in ("teto", "gasto", "reservado"):
        op.create_check_constraint(coluna, "execucao", _regra_dinheiro(coluna))
    op.drop_constraint(op.f("ck_execucao_estado"), "execucao", type_="check")
    op.create_check_constraint(
        "estado",
        "execucao",
        "estado IN ('rodando', 'interrompida', 'pausada_por_teto', 'concluida', 'falhou')",
    )
    # As conversas que faltaram não têm tarefa, então não há o que retomar. O fim é desconhecido.
    op.execute("""
        UPDATE execucao
        SET estado = 'falhou',
            motivo = 'Não terminou antes da migração 0002 e não pode ser retomada.'
        WHERE estado = 'rodando'
    """)

    # Conversas: cada uma ganha a tarefa que a teria produzido.
    op.execute("""
        INSERT INTO tarefa (execucao_id, cenario_versao_id, lado, repeticao, ordem, semente,
                            estado, tentativa)
        SELECT execucao_id, cenario_versao_id, 'A', 1,
               row_number() OVER (PARTITION BY execucao_id ORDER BY ordem, criada_em, id) - 1,
               semente, 'concluida', 1
        FROM conversa
    """)
    op.add_column("conversa", sa.Column("tarefa_id", sa.BigInteger))
    op.add_column("conversa", sa.Column("tentativa", sa.Integer))
    op.execute("""
        UPDATE conversa SET tarefa_id = tarefa.id, tentativa = tarefa.tentativa
        FROM tarefa
        WHERE tarefa.execucao_id = conversa.execucao_id
          AND tarefa.cenario_versao_id = conversa.cenario_versao_id
    """)
    op.alter_column("conversa", "tarefa_id", nullable=False)
    op.alter_column("conversa", "tentativa", nullable=False)
    op.create_foreign_key(
        op.f("fk_conversa_tarefa_id"),
        "conversa",
        "tarefa",
        ["tarefa_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(op.f("uq_conversa_tarefa_id"), "conversa", ["tarefa_id"])
    op.drop_constraint(
        op.f("uq_conversa_execucao_id_cenario_versao_id"), "conversa", type_="unique"
    )
    op.create_index("ix_conversa_execucao_id", "conversa", ["execucao_id"])


def downgrade() -> None:
    """Preserva as conversas; tarefas não concluídas, tetos, preços e chamadas são apagados."""
    op.execute("LOCK TABLE execucao, execucao_lado, tarefa, conversa IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("""
            SELECT EXISTS (SELECT FROM execucao_lado WHERE lado = 'B')
                OR EXISTS (SELECT FROM tarefa WHERE repeticao > 1)
        """)
    ):
        raise CommandError(
            "Não é possível voltar para a versão 0001: há execução com lado B ou repetição maior "
            "que 1, que a versão antiga não sabe guardar. Nada foi alterado."
        )

    op.drop_index("ix_conversa_execucao_id", "conversa")
    op.create_unique_constraint(
        op.f("uq_conversa_execucao_id_cenario_versao_id"),
        "conversa",
        ["execucao_id", "cenario_versao_id"],
    )
    # As restrições das colunas saem junto com elas.
    op.drop_column("conversa", "tarefa_id")
    op.drop_column("conversa", "tentativa")

    op.add_column("execucao", sa.Column("agente", sa.String))
    op.execute("""
        UPDATE execucao SET agente = execucao_lado.agente
        FROM execucao_lado WHERE execucao_lado.execucao_id = execucao.id
    """)
    op.alter_column("execucao", "agente", nullable=False)
    op.drop_constraint(op.f("ck_execucao_estado"), "execucao", type_="check")
    op.execute("""
        UPDATE execucao SET estado = 'falhou'
        WHERE estado IN ('interrompida', 'pausada_por_teto')
    """)
    op.create_check_constraint("estado", "execucao", "estado IN ('rodando', 'concluida', 'falhou')")
    for coluna in (
        "repeticoes", "tempo_turno_s", "teto", "gasto", "reservado", "moeda", "precos", "motivo",
    ):  # fmt: skip
        op.drop_column("execucao", coluna)

    for tabela in ("chamada", "tarefa", "execucao_lado"):
        op.drop_table(tabela)
