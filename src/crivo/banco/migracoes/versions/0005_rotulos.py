"""Rodadas de rotulagem às cegas e os rótulos de cada uma."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

APELIDO = "'^[a-z0-9]+(-[a-z0-9]+)*$'"


def upgrade() -> None:
    # As chaves estrangeiras precisam desta trava nas duas: obter de uma vez evita impasse.
    op.execute("LOCK TABLE execucao, conversa IN SHARE ROW EXCLUSIVE MODE")
    op.create_table(
        "rodada_rotulo",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column(
            "execucao_id",
            sa.Uuid,
            sa.ForeignKey("execucao.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("criterio", sa.String, nullable=False),
        sa.Column("pergunta", sa.String, nullable=False),
        sa.Column("anotador", sa.String, nullable=False),
        sa.Column(
            "criada_em", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("execucao_id", "criterio", "anotador"),
        sa.CheckConstraint(f"criterio ~ {APELIDO}", name="criterio"),
        sa.CheckConstraint("pergunta <> ''", name="pergunta"),
        sa.CheckConstraint(f"anotador ~ {APELIDO}", name="anotador"),
    )
    op.create_table(
        "rotulo_humano",
        sa.Column(
            "rodada_id",
            sa.Uuid,
            sa.ForeignKey("rodada_rotulo.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("ordem", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column(
            "conversa_id",
            sa.Uuid,
            sa.ForeignKey("conversa.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("resultado", sa.String),
        sa.Column("observacao", sa.String),
        sa.Column("rotulado_em", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("rodada_id", "conversa_id"),
        sa.CheckConstraint("ordem >= 1", name="ordem"),
        sa.CheckConstraint("resultado IN ('passou', 'falhou', 'nao_avaliavel')", name="resultado"),
        sa.CheckConstraint("(resultado IS NULL) = (rotulado_em IS NULL)", name="rotulado_em"),
    )
    # Trocar a pergunta ou a conversa mudaria o sentido de um rótulo já dado.
    op.execute("""
        CREATE FUNCTION recusar_mudanca_rodada() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'a rodada de rótulos é imutável: crie outra'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER rodada_rotulo_imutavel
        BEFORE UPDATE ON rodada_rotulo
        FOR EACH ROW EXECUTE FUNCTION recusar_mudanca_rodada()
    """)
    op.execute("""
        CREATE TRIGGER rotulo_humano_conversa_imutavel
        BEFORE UPDATE OF rodada_id, ordem, conversa_id ON rotulo_humano
        FOR EACH ROW EXECUTE FUNCTION recusar_mudanca_rodada()
    """)


def downgrade() -> None:
    """Só desce quando nenhuma rodada foi criada."""
    op.execute("LOCK TABLE rodada_rotulo, rotulo_humano IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM rodada_rotulo)")):
        raise CommandError(
            "Não é possível voltar para a versão 0004: há rodadas de rótulos gravadas, que a "
            "versão antiga não sabe guardar. Nada foi alterado."
        )

    # Os gatilhos saem junto com as tabelas.
    op.drop_table("rotulo_humano")
    op.drop_table("rodada_rotulo")
    op.execute("DROP FUNCTION recusar_mudanca_rodada()")
