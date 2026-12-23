"""Banco temporário para os testes: cada um é criado aqui e só ele é apagado no final."""

import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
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


@pytest.fixture
def crivo(tmp_path: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Chama o comando instalado, em outro processo e em uma pasta sem .env."""
    executavel = shutil.which("crivo", path=Path(sys.executable).parent)
    assert executavel, "o comando crivo não está instalado; execute `uv sync --locked`"

    def _crivo(*argumentos: object, url: str | None = None):
        ambiente = {k: v for k, v in os.environ.items() if k != "CRIVO_BANCO_URL"}
        if url is not None:
            ambiente["CRIVO_BANCO_URL"] = url
        return subprocess.run(  # noqa: S603
            [executavel, *map(str, argumentos)],
            cwd=tmp_path,
            env=ambiente,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )

    return _crivo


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


@pytest.fixture
def banco_proprio(servidor: Engine) -> Iterator[str]:
    """URL de um banco migrado só deste teste, para gravações de verdade e contagens."""
    with _banco_temporario(servidor) as url:
        motor = criar_motor(url)
        migrar(motor)
        motor.dispose()
        yield url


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
