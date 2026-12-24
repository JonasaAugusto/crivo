"""Julgamentos do juiz por LLM, com a prova e a versão, separados dos vereditos por código."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A chave estrangeira precisa desta trava. Nada mais do que já existe é tocado.
    op.execute("LOCK TABLE conversa IN SHARE ROW EXCLUSIVE MODE")
    op.create_table(
        "julgamento",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column(
            "conversa_id",
            sa.Uuid,
            sa.ForeignKey("conversa.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("criterio", sa.String, nullable=False),
        sa.Column("pergunta", sa.String, nullable=False),
        sa.Column("versao_juiz", sa.String, nullable=False),
        sa.Column("modelo", sa.String, nullable=False),
        sa.Column("digest_modelo", sa.String, nullable=False),
        sa.Column("configuracao", JSONB, nullable=False),
        sa.Column("resultado", sa.String),
        sa.Column("trecho", sa.String),
        sa.Column("turno", sa.Integer),
        sa.Column("motivo_recusa", sa.String),
        sa.Column("tentativas", sa.Integer, nullable=False),
        sa.Column("tokens_entrada", sa.Integer),
        sa.Column("tokens_saida", sa.Integer),
        sa.Column("latencia_ms", sa.Integer, nullable=False),
        sa.Column(
            "criado_em", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("conversa_id", "criterio", "versao_juiz"),
        sa.CheckConstraint("criterio ~ '^[a-z0-9]+(-[a-z0-9]+)*$'", name="criterio"),
        sa.CheckConstraint("pergunta <> ''", name="pergunta"),
        sa.CheckConstraint("versao_juiz <> ''", name="versao_juiz"),
        sa.CheckConstraint("modelo <> ''", name="modelo"),
        sa.CheckConstraint("digest_modelo ~ '^[0-9a-f]{64}$'", name="digest_modelo"),
        sa.CheckConstraint("jsonb_typeof(configuracao) = 'object'", name="configuracao"),
        sa.CheckConstraint("resultado IN ('passou', 'falhou', 'nao_avaliavel')", name="resultado"),
        sa.CheckConstraint("trecho <> ''", name="trecho"),
        sa.CheckConstraint("turno >= 1", name="turno"),
        sa.CheckConstraint("motivo_recusa <> ''", name="motivo_recusa"),
        # Ou há resultado com a prova inteira, ou só o motivo da recusa.
        sa.CheckConstraint(
            "num_nonnulls(resultado, trecho, turno) = "
            "CASE WHEN motivo_recusa IS NULL THEN 3 ELSE 0 END",
            name="resposta",
        ),
        sa.CheckConstraint("tentativas >= 0", name="tentativas"),
        sa.CheckConstraint("tokens_entrada >= 0", name="tokens_entrada"),
        sa.CheckConstraint("tokens_saida >= 0", name="tokens_saida"),
        sa.CheckConstraint("latencia_ms >= 0", name="latencia_ms"),
    )
    op.execute("""
        CREATE FUNCTION recusar_mudanca_julgamento() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'o julgamento é imutável: julgue de novo com outra versão do juiz'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER julgamento_imutavel
        BEFORE UPDATE ON julgamento
        FOR EACH ROW EXECUTE FUNCTION recusar_mudanca_julgamento()
    """)


def downgrade() -> None:
    """Só desce quando não há julgamento. Rodadas e rótulos continuam onde estão."""
    op.execute("LOCK TABLE julgamento IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM julgamento)")):
        raise CommandError(
            "Não é possível voltar para a versão 0005: há julgamentos do juiz gravados, que a "
            "versão antiga não sabe guardar. Nada foi alterado."
        )

    # O gatilho sai junto com a tabela.
    op.drop_table("julgamento")
    op.execute("DROP FUNCTION recusar_mudanca_julgamento()")
