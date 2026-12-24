"""Regra da comparação, gravada ao criar a execução e imutável."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("LOCK TABLE execucao IN ACCESS EXCLUSIVE MODE")
    # As execuções que já existem ficam com nulo: elas não tinham regra.
    op.add_column("execucao", sa.Column("regra", JSONB))
    op.create_check_constraint("regra", "execucao", "jsonb_typeof(regra) = 'object'")
    op.execute("""
        CREATE FUNCTION recusar_mudanca_regra() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'a regra da comparação é imutável: crie uma nova execução'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    # Como texto, porque para o JSONB 10 e 10.0 são iguais, e o Crivo só lê o primeiro.
    op.execute("""
        CREATE TRIGGER execucao_regra_imutavel
        BEFORE UPDATE OF regra ON execucao
        FOR EACH ROW WHEN (OLD.regra::text IS DISTINCT FROM NEW.regra::text)
        EXECUTE FUNCTION recusar_mudanca_regra()
    """)


def downgrade() -> None:
    """Só desce quando nenhuma execução tem regra."""
    op.execute("LOCK TABLE execucao IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT FROM execucao WHERE regra IS NOT NULL)")
    ):
        raise CommandError(
            "Não é possível voltar para a versão 0003: há execuções com a regra da comparação "
            "gravada, que a versão antiga não sabe guardar. Nada foi alterado."
        )

    op.execute("DROP TRIGGER execucao_regra_imutavel ON execucao")
    op.execute("DROP FUNCTION recusar_mudanca_regra()")
    # A regra CHECK sai junto com a coluna.
    op.drop_column("execucao", "regra")
