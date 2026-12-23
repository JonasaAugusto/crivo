"""Ambiente do Alembic. A conexão vem de `crivo.banco.conexao.config_alembic`."""

from alembic import context

from crivo.banco.modelos import Base

context.configure(connection=context.config.attributes["conexao"], target_metadata=Base.metadata)

with context.begin_transaction():
    context.run_migrations()
