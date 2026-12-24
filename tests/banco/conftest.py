"""Banco temporário para os testes: cada um é criado aqui e só ele é apagado no final."""

import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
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


def _comando(argumentos: tuple[object, ...]) -> list[str]:
    executavel = shutil.which("crivo", path=Path(sys.executable).parent)
    assert executavel, "o comando crivo não está instalado; execute `uv sync --locked`"
    return [executavel, *map(str, argumentos)]


def _ambiente(url: str | None) -> dict[str, str]:
    ambiente = {k: v for k, v in os.environ.items() if k != "CRIVO_BANCO_URL"}
    return ambiente if url is None else ambiente | {"CRIVO_BANCO_URL": url}


@pytest.fixture
def crivo(tmp_path: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Chama o comando instalado, em outro processo e em uma pasta sem .env."""

    def _crivo(*argumentos: object, url: str | None = None, prazo: float = 30):
        return subprocess.run(  # noqa: S603
            _comando(argumentos),
            cwd=tmp_path,
            env=_ambiente(url),
            capture_output=True,
            encoding="utf-8",
            timeout=prazo,
        )

    return _crivo


def _esperar[T](condicao: Callable[[], T], prazo: float = 20) -> T:
    """Repete a consulta até ela dar um valor verdadeiro, e o devolve."""
    limite = time.monotonic() + prazo
    while not (valor := condicao()):
        assert time.monotonic() < limite, f"a condição não se cumpriu em {prazo:g} s"
        time.sleep(0.05)
    return valor


@pytest.fixture(scope="session")
def esperar() -> Callable[..., object]:
    return _esperar


class ComandoSolto:
    """O comando rodando ao lado do teste.

    No Windows, `crivo.exe` é um lançador. O PID do Crivo de verdade vem do agente do teste, que
    cria um arquivo vazio chamado `<pid do pai>-<pid dele>.agente` ao ser importado.
    """

    def __init__(self, pasta: Path, argumentos: tuple[object, ...], url: str) -> None:
        self._pasta = pasta
        for antigo in pasta.glob("*.agente"):
            antigo.unlink()
        opcoes = {}
        if sys.platform == "win32":
            import ctypes

            # Um terminal de automação pode ignorar Ctrl+C, e quem nasce dele herdaria isso.
            ctypes.WinDLL("kernel32").SetConsoleCtrlHandler(None, False)
            # Console próprio e oculto: o sinal enviado a ele não alcança o pytest.
            opcoes["creationflags"] = subprocess.CREATE_NEW_CONSOLE
            opcoes["startupinfo"] = subprocess.STARTUPINFO(
                dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE
            )
        with (pasta / "saida.txt").open("wb") as saida, (pasta / "erro.txt").open("wb") as erro:
            self.lancador = subprocess.Popen(  # noqa: S603
                _comando(argumentos),
                cwd=pasta,
                env=_ambiente(url),
                stdin=subprocess.DEVNULL,
                stdout=saida,
                stderr=erro,
                **opcoes,
            )

    def _pids(self, parte: int) -> set[int]:
        return {int(a.stem.split("-")[parte]) for a in self._pasta.glob("*.agente")}

    @property
    def agentes(self) -> set[int]:
        return self._pids(1)

    @property
    def pid(self) -> int:
        (pid,) = _esperar(lambda: self._pids(0))
        return pid

    @property
    def saida(self) -> str:
        return (self._pasta / "saida.txt").read_text(encoding="utf-8")

    @property
    def erro(self) -> str:
        return (self._pasta / "erro.txt").read_text(encoding="utf-8")

    def interromper(self) -> None:
        """Ctrl+C de verdade."""
        assert self.lancador.poll() is None, self.erro
        if sys.platform == "win32":
            ajudante = [sys.executable, PASTA / "enviar_ctrl_c.py", str(self.pid)]
            envio = subprocess.run(ajudante, capture_output=True, text=True, timeout=10)  # noqa: S603
            assert envio.returncode == 0, envio.stderr
        else:
            os.kill(self.pid, signal.SIGINT)

    def matar(self) -> None:
        """Morte à força, sem chance de limpeza."""
        assert self.lancador.poll() is None, self.erro
        # No Windows, os.kill com SIGTERM é o TerminateProcess.
        os.kill(self.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        self.lancador.wait(10)

    def encerrar(self) -> None:
        # Com o lançador vivo, o PID do Crivo ainda é dele e não de um programa alheio.
        if self.lancador.poll() is None:
            for pid in self._pids(0):
                with suppress(OSError):
                    os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            self.lancador.kill()
            self.lancador.wait(10)


@pytest.fixture
def crivo_solto(tmp_path: Path) -> Iterator[Callable[..., ComandoSolto]]:
    """Inicia o comando sem esperar. O que ainda rodar no fim do teste é encerrado."""
    iniciados: list[ComandoSolto] = []

    def _iniciar(*argumentos: object, url: str) -> ComandoSolto:
        iniciados.append(ComandoSolto(tmp_path, argumentos, url))
        return iniciados[-1]

    yield _iniciar
    for comando in iniciados:
        comando.encerrar()


@pytest.fixture
def abrir_painel(crivo_solto, banco_proprio, tmp_path) -> Callable[..., tuple[ComandoSolto, str]]:
    """Inicia `crivo painel` no banco do teste e devolve o comando e o endereço que ele mostrou."""

    def _abrir(*opcoes: object) -> tuple[ComandoSolto, str]:
        comando = crivo_solto("painel", *opcoes, url=banco_proprio)
        # O painel não chama agente, que é quem diria o PID. O lançador divide o console com ele.
        (tmp_path / f"{comando.lancador.pid}-0.agente").touch()

        def endereco():
            assert comando.lancador.poll() is None, comando.erro
            return re.search(r"^Painel aberto em (http://127\.0\.0\.1:\d+)$", comando.saida, re.M)

        return comando, _esperar(endereco)[1]

    return _abrir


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
