"""Banco temporário para os testes: cada um é criado aqui e só ele é apagado no final."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import Engine, make_url, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from crivo.banco.conexao import criar_motor, migrar
from crivo.config import Config

PASTA = Path(__file__).parent
RAIZ = PASTA.parents[1]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if item.path.is_relative_to(PASTA):
            item.add_marker(pytest.mark.banco)


@pytest.fixture(scope="session")
def servidor() -> Iterator[Engine]:
    # O último arquivo prevalece, e a variável de ambiente prevalece sobre os dois.
    config = Config.carregar(RAIZ / ".env.example", RAIZ / ".env")
    motor = criar_motor(config.banco_url.get_secret_value())
    try:
        motor.connect().close()
    except OperationalError:
        pytest.fail(
            f"PostgreSQL não respondeu em {motor.url.host}:{motor.url.port}. "
            "Execute `docker compose up -d --wait` na raiz do projeto.",
            pytrace=False,
        )
    yield motor
    motor.dispose()


@contextmanager
def _banco_temporario(servidor: Engine) -> Iterator[str]:
    nome = f"crivo_teste_{uuid.uuid4().hex}"
    administrador = servidor.execution_options(isolation_level="AUTOCOMMIT")
    with administrador.connect() as conexao:
        conexao.execute(text(f'CREATE DATABASE "{nome}"'))
    try:
        yield make_url(servidor.url).set(database=nome).render_as_string(hide_password=False)
    finally:
        with administrador.connect() as conexao:
            conexao.execute(text(f'DROP DATABASE "{nome}" WITH (FORCE)'))


@pytest.fixture
def motor_vazio(servidor: Engine) -> Iterator[Engine]:
    """Banco sem migrações, exclusivo do teste."""
    with _banco_temporario(servidor) as url:
        motor = criar_motor(url)
        yield motor
        motor.dispose()


@pytest.fixture(scope="session")
def banco_url(servidor: Engine) -> Iterator[str]:
    """URL de um banco migrado, compartilhado pela suíte."""
    with _banco_temporario(servidor) as url:
        motor = criar_motor(url)
        migrar(motor)
        motor.dispose()
        yield url


@pytest.fixture(scope="session")
def motor(banco_url: str) -> Iterator[Engine]:
    motor = criar_motor(banco_url)
    yield motor
    motor.dispose()


@pytest.fixture
def sessao(motor: Engine) -> Iterator[Session]:
    """Sessão cujas gravações são desfeitas no final do teste, mesmo após commit."""
    with motor.connect() as conexao:
        transacao = conexao.begin()
        with Session(conexao, join_transaction_mode="create_savepoint") as sessao:
            yield sessao
        transacao.rollback()
