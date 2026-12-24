"""Servidor HTTP local e programável, e o painel no ar: nenhum teste precisa sair da máquina."""

import json
import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import Engine

from crivo.painel.app import criar_app
from crivo.painel.servidor import abrir_soquete, criar_servidor


@dataclass(frozen=True)
class Pedido:
    metodo: str
    caminho: str
    cabecalhos: dict[str, str]  # nomes em minúsculas
    corpo: bytes

    @property
    def json(self) -> Any:
        return json.loads(self.corpo)


class Conexao:
    """O lado do servidor em uma conexão, entregue à função do teste."""

    def __init__(self, servidor: "ServidorLocal", sock: socket.socket) -> None:
        self._servidor = servidor
        self._sock = sock

    def ler_pedido(self) -> Pedido:
        with self._sock.makefile("rb") as leitor:
            metodo, caminho, _ = leitor.readline().decode("ascii").split()
            cabecalhos = {}
            while linha := leitor.readline().decode("latin-1").strip():
                nome, valor = linha.split(":", 1)
                cabecalhos[nome.lower()] = valor.strip()
            corpo = leitor.read(int(cabecalhos.get("content-length", 0)))
        pedido = Pedido(metodo, caminho, cabecalhos, corpo)
        self._servidor.pedidos.append(pedido)
        return pedido

    def enviar(self, dados: bytes) -> None:
        self._sock.sendall(dados)

    def pingar(self, dados: bytes, intervalo: float = 0.05) -> None:
        """Envia um byte por vez."""
        for byte in dados:
            self.enviar(bytes([byte]))
            if self.esperar_fim(intervalo):
                return

    def responder(
        self, corpo: Any = None, *, status: int = 200, cabecalhos: dict[str, str] | None = None
    ) -> None:
        """Responde com JSON, ou com os bytes recebidos."""
        dados = corpo if isinstance(corpo, bytes) else json.dumps(corpo).encode()
        campos = {"Content-Type": "application/json", "Content-Length": str(len(dados))}
        linhas = [f"{nome}: {valor}\r\n" for nome, valor in (campos | (cabecalhos or {})).items()]
        self.enviar(f"HTTP/1.1 {status} X\r\n{''.join(linhas)}\r\n".encode("latin-1") + dados)

    def esperar_fim(self, prazo: float = 30) -> bool:
        """Fica em silêncio até o teste terminar."""
        return self._servidor.encerrando.wait(prazo)


class ServidorLocal:
    def __init__(self, atender: Callable[[Conexao], None]) -> None:
        self.pedidos: list[Pedido] = []
        self.conexoes = 0
        self.encerrando = threading.Event()
        self._atender = atender
        self._falhas: list[Exception] = []
        self._abertas: list[tuple[socket.socket, threading.Thread]] = []
        self._escuta = socket.create_server(("127.0.0.1", 0))
        self._escuta.settimeout(0.05)
        self.porta: int = self._escuta.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.porta}"
        self._aceitador = threading.Thread(target=self._aceitar)
        self._aceitador.start()

    def _aceitar(self) -> None:
        while not self.encerrando.is_set():
            with suppress(TimeoutError):
                sock, _ = self._escuta.accept()
                sock.settimeout(10)
                self.conexoes += 1
                tarefa = threading.Thread(target=self._cuidar, args=(sock,))
                self._abertas.append((sock, tarefa))
                tarefa.start()

    def _cuidar(self, sock: socket.socket) -> None:
        with sock:
            try:
                self._atender(Conexao(self, sock))
            except OSError:
                pass  # o cliente desistiu, o que vários testes provocam
            except Exception as erro:
                self._falhas.append(erro)

    def encerrar(self) -> None:
        self.encerrando.set()
        self._aceitador.join()
        self._escuta.close()
        for sock, tarefa in self._abertas:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            tarefa.join()
        assert not self._falhas, self._falhas


@pytest.fixture
def servidor_http() -> Iterator[Callable[[Callable[[Conexao], None]], ServidorLocal]]:
    """Cria servidores em 127.0.0.1, em porta livre. A função recebida atende cada conexão."""
    criados: list[ServidorLocal] = []

    def _criar(atender: Callable[[Conexao], None]) -> ServidorLocal:
        criados.append(ServidorLocal(atender))
        return criados[-1]

    yield _criar
    for servidor in criados:
        servidor.encerrar()


@pytest.fixture
def painel() -> Callable[..., Any]:
    """`with painel(motor) as endereco`: o servidor de verdade, em porta livre.

    `preparar` recebe o app antes de ele atender, para o teste acrescentar uma página.
    """

    @contextmanager
    def _abrir(motor: Engine, preparar: Callable[[FastAPI], None] | None = None) -> Iterator[str]:
        with abrir_soquete(0) as soquete:
            porta = soquete.getsockname()[1]
            app = criar_app(motor, porta)
            if preparar:
                preparar(app)
            servidor = criar_servidor(app)
            tarefa = threading.Thread(target=servidor.run, kwargs={"sockets": [soquete]})
            tarefa.start()
            try:
                yield f"http://127.0.0.1:{porta}"
            finally:
                servidor.should_exit = True
                tarefa.join(15)
                assert not tarefa.is_alive(), "o painel não encerrou"

    return _abrir
