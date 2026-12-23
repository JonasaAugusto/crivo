"""Cenários versionados, execuções, conversas, turnos e vereditos."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def _id_sequencial() -> sa.Column:
    return sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True)


def _agora(nome: str) -> sa.Column:
    return sa.Column(nome, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def _referencia(coluna: str, tipo: sa.types.TypeEngine, alvo: str) -> sa.Column:
    return sa.Column(coluna, tipo, sa.ForeignKey(alvo, ondelete="RESTRICT"), nullable=False)


def upgrade() -> None:
    op.create_table(
        "cenario_versao",
        _id_sequencial(),
        sa.Column("cenario_id", sa.String, nullable=False),
        sa.Column("numero", sa.Integer, nullable=False),
        sa.Column("hash", sa.String, nullable=False),
        sa.Column("conteudo", JSONB, nullable=False),
        _agora("criado_em"),
        sa.UniqueConstraint("cenario_id", "numero"),
        sa.UniqueConstraint("cenario_id", "hash"),
    )
    op.execute("""
        CREATE FUNCTION recusar_mudanca_cenario_versao() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'cenario_versao é imutável: registre uma nova versão'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER cenario_versao_imutavel
        BEFORE UPDATE OR DELETE ON cenario_versao
        FOR EACH ROW EXECUTE FUNCTION recusar_mudanca_cenario_versao()
    """)
    # TRUNCATE não aciona gatilhos de linha.
    op.execute("""
        CREATE TRIGGER cenario_versao_sem_truncate
        BEFORE TRUNCATE ON cenario_versao
        FOR EACH STATEMENT EXECUTE FUNCTION recusar_mudanca_cenario_versao()
    """)

    op.create_table(
        "execucao",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("agente", sa.String, nullable=False),
        sa.Column("rotulo", sa.String),
        sa.Column("modo", sa.String, nullable=False),
        sa.Column("semente", sa.BigInteger, nullable=False),
        sa.Column("estado", sa.String, nullable=False),
        _agora("criada_em"),
        sa.Column("terminada_em", sa.DateTime(timezone=True)),
        sa.CheckConstraint("modo IN ('simulado')", name="modo"),
        sa.CheckConstraint("estado IN ('rodando', 'concluida', 'falhou')", name="estado"),
    )
    op.create_table(
        "conversa",
        sa.Column("id", sa.Uuid, primary_key=True),
        _referencia("execucao_id", sa.Uuid(), "execucao.id"),
        _referencia("cenario_versao_id", sa.BigInteger(), "cenario_versao.id"),
        sa.Column("ordem", sa.Integer, nullable=False),
        sa.Column("semente", sa.BigInteger, nullable=False),
        sa.Column("encerramento", sa.String, nullable=False),
        sa.Column("estado_final", JSONB, nullable=False),
        sa.Column("erro", sa.String),
        _agora("criada_em"),
        sa.UniqueConstraint("execucao_id", "cenario_versao_id"),
        sa.CheckConstraint(
            "encerramento IN "
            "('satisfeito', 'desistiu', 'sem_saida', 'limite_turnos', 'erro_agente')",
            name="encerramento",
        ),
    )
    op.create_table(
        "turno",
        _id_sequencial(),
        _referencia("conversa_id", sa.Uuid(), "conversa.id"),
        sa.Column("ordem", sa.Integer, nullable=False),
        sa.Column("papel", sa.String, nullable=False),
        sa.Column("texto", sa.String, nullable=False),
        sa.Column("chamadas", JSONB, nullable=False),
        sa.UniqueConstraint("conversa_id", "ordem"),
        sa.CheckConstraint("papel IN ('cliente', 'agente')", name="papel"),
    )
    op.create_table(
        "veredito",
        _id_sequencial(),
        _referencia("conversa_id", sa.Uuid(), "conversa.id"),
        sa.Column("criterio_id", sa.String, nullable=False),
        sa.Column("tipo", sa.String, nullable=False),
        sa.Column("avaliador_versao", sa.String, nullable=False),
        sa.Column("resultado", sa.String, nullable=False),
        sa.Column("evidencia", sa.String, nullable=False),
        _agora("criado_em"),
        sa.UniqueConstraint("conversa_id", "criterio_id", "avaliador_versao"),
        sa.CheckConstraint("resultado IN ('passou', 'falhou', 'nao_avaliavel')", name="resultado"),
    )


def downgrade() -> None:
    for tabela in ("veredito", "turno", "conversa", "execucao", "cenario_versao"):
        op.drop_table(tabela)
    op.execute("DROP FUNCTION recusar_mudanca_cenario_versao()")
