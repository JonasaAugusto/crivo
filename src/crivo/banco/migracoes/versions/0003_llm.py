"""Cliente por LLM, agente remoto e valores que o agente não informa."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError
from sqlalchemy.dialects.postgresql import JSONB

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

ENCERRAMENTOS = "'satisfeito', 'desistiu', 'sem_saida', 'limite_turnos', 'erro_agente'"


def _trocar_regra(tabela: str, nome: str, regra: str) -> None:
    op.drop_constraint(op.f(f"ck_{tabela}_{nome}"), tabela, type_="check")
    op.create_check_constraint(nome, tabela, regra)


def upgrade() -> None:
    # Impede que um processo da versão anterior grave no meio da conversão.
    op.execute("LOCK TABLE execucao, execucao_lado, conversa, turno IN ACCESS EXCLUSIVE MODE")

    op.add_column("execucao", sa.Column("simulador", JSONB))
    _trocar_regra("execucao", "modo", "modo IN ('simulado', 'llm')")
    op.create_check_constraint("simulador", "execucao", "(simulador IS NOT NULL) = (modo = 'llm')")
    op.add_column("execucao_lado", sa.Column("config", JSONB))

    op.add_column("conversa", sa.Column("simulador_invalido", JSONB))
    op.alter_column("conversa", "estado_final", nullable=True)
    _trocar_regra(
        "conversa", "encerramento", f"encerramento IN ({ENCERRAMENTOS}, 'erro_simulador')"
    )
    op.alter_column("turno", "chamadas", nullable=True)

    op.create_table(
        "leitura_simulador",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column(
            "conversa_id",
            sa.Uuid,
            sa.ForeignKey("conversa.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("invalido", sa.Boolean, nullable=False),
        sa.Column("observacao", sa.String),
        sa.Column(
            "lida_em", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("conversa_id"),
    )


def downgrade() -> None:
    """Só desce quando nada do que a versão 0003 trouxe foi usado."""
    op.execute(
        "LOCK TABLE execucao, execucao_lado, conversa, turno, leitura_simulador "
        "IN ACCESS EXCLUSIVE MODE"
    )
    if op.get_bind().scalar(
        sa.text("""
            SELECT EXISTS (SELECT FROM execucao WHERE modo = 'llm')
                OR EXISTS (SELECT FROM execucao_lado WHERE config IS NOT NULL)
                OR EXISTS (SELECT FROM conversa
                           WHERE encerramento = 'erro_simulador'
                              OR estado_final IS NULL
                              OR simulador_invalido IS NOT NULL)
                OR EXISTS (SELECT FROM turno WHERE chamadas IS NULL)
                OR EXISTS (SELECT FROM leitura_simulador)
        """)
    ):
        raise CommandError(
            "Não é possível voltar para a versão 0002: há dados de cliente por LLM ou de agente "
            "remoto, que a versão antiga não sabe guardar. Nada foi alterado."
        )

    op.drop_table("leitura_simulador")
    op.alter_column("turno", "chamadas", nullable=False)
    _trocar_regra("conversa", "encerramento", f"encerramento IN ({ENCERRAMENTOS})")
    op.alter_column("conversa", "estado_final", nullable=False)
    op.drop_column("conversa", "simulador_invalido")
    op.drop_column("execucao_lado", "config")
    # A regra que liga as duas colunas sai junto com `simulador`.
    op.drop_column("execucao", "simulador")
    _trocar_regra("execucao", "modo", "modo IN ('simulado')")
