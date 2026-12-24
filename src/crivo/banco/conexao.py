"""Conexão com o PostgreSQL e aplicação das migrações."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from alembic import command
from alembic.config import Config as ConfigAlembic
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, create_engine, event, make_url
from sqlalchemy.exc import ArgumentError, OperationalError

# WSAEADDRINUSE: o Windows sorteou uma porta local que ainda está em TIME_WAIT.
_PORTA_LOCAL_OCUPADA = "10048"
_TENTATIVAS_PORTA = 5


class ErroBanco(Exception):
    pass


def _conectar_em_outra_porta(dialeto: Any, _registro: Any, args: Any, opcoes: Any) -> Any:
    """Repete só quando a conexão nem saiu da máquina; qualquer outra falha segue como veio."""
    for _ in range(_TENTATIVAS_PORTA - 1):
        try:
            return dialeto.connect(*args, **opcoes)
        except dialeto.dbapi.OperationalError as erro:
            if _PORTA_LOCAL_OCUPADA not in str(erro):
                raise
    return dialeto.connect(*args, **opcoes)


def criar_motor(url: str, *, conexoes: int | None = None) -> Engine:
    """`conexoes` fixa o máximo de conexões abertas; sem ele, vale o padrão do SQLAlchemy."""
    # As mensagens não encadeiam o erro original para nunca exibir a URL, que contém a senha.
    try:
        endereco = make_url(url)
    except (ArgumentError, ValueError):
        raise ErroBanco("CRIVO_BANCO_URL inválida. Veja o formato em .env.example.") from None
    if endereco.drivername not in ("postgresql", "postgresql+psycopg"):
        raise ErroBanco("CRIVO_BANCO_URL precisa começar com postgresql+psycopg://.")
    pool = {} if conexoes is None else {"pool_size": conexoes, "max_overflow": 0}
    motor = create_engine(
        endereco.set(drivername="postgresql+psycopg"),
        connect_args={"connect_timeout": 5},
        # Conexão guardada que morreu com o banco é trocada antes do uso, e não vira erro.
        pool_pre_ping=True,
        **pool,
    )
    event.listen(motor, "do_connect", _conectar_em_outra_porta)
    return motor


def config_alembic(conexao: Connection | None = None) -> ConfigAlembic:
    config = ConfigAlembic()
    config.set_main_option("script_location", "crivo.banco:migracoes")
    # Pelo objeto, e não pela URL em texto: o Alembic interpretaria um % na senha.
    config.attributes["conexao"] = conexao
    return config


@contextmanager
def _conectar(motor: Engine) -> Iterator[Connection]:
    """Abre uma transação; só a falha de conexão vira ErroBanco."""
    try:
        conexao = motor.connect()
    except OperationalError:
        url = motor.url
        raise ErroBanco(
            f"Não foi possível conectar ao banco {url.database} em {url.host}:{url.port or 5432}. "
            "Execute `docker compose up -d --wait` e confira CRIVO_BANCO_URL."
        ) from None
    with conexao, conexao.begin():
        yield conexao


def migrar(motor: Engine) -> None:
    with _conectar(motor) as conexao:
        command.upgrade(config_alembic(conexao), "head")


def exigir_banco_pronto(motor: Engine, *, desde: str | None = None) -> None:
    """Exige a última versão. Com `desde`, aceita também dela em diante.

    `desde` é só para comando que não usa nada do que veio depois daquela versão.
    """
    roteiro = ScriptDirectory.from_config(config_alembic())
    aceitas = set(roteiro.get_heads())
    if desde is not None:
        aceitas |= {versao.revision for versao in roteiro.walk_revisions(desde, "head")}
    with _conectar(motor) as conexao:
        atual = MigrationContext.configure(conexao).get_current_revision()
    if atual not in aceitas:
        raise ErroBanco(
            f"O banco {motor.url.database} não está na versão esperada. "
            "Execute `uv run crivo banco migrar`."
        )
