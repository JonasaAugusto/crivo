"""Lanchonete fictícia servida em HTTP, para testar os adaptadores remotos na própria máquina.

Uso: python -m crivo.demo.servidor --porta 8010

Só escuta em 127.0.0.1 e não registra os pedidos, que têm o texto das conversas.
"""

import json
import os
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Annotated, Any

import typer

from crivo.cli_ptbr import Comando, executar_app
from crivo.contratos import ContextoAgente, RespostaAgente
from crivo.demo.lanchonete import responder

ENDERECO = "127.0.0.1"
LIMITE_CORPO = 1024 * 1024  # bytes
MAXIMO_CONVERSAS = 1000
MODELO = "lanchonete-ficticia"


class _Recusa(Exception):
    def __init__(self, codigo: int, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo = codigo


class _Conversas:
    """Estado das conversas por HTTP. Ao passar do máximo, a que está parada há mais tempo sai."""

    def __init__(self) -> None:
        self._cadeado = threading.Lock()
        self._estados: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def responder(self, conversa_id: str, turno: int, mensagem: str, semente: int) -> bytes:
        with self._cadeado:
            if turno == 1:
                self._estados[conversa_id] = {}
            elif conversa_id not in self._estados:
                # Recomeçar do zero em silêncio pareceria um erro do atendente.
                raise _Recusa(409, "conversa desconhecida ou antiga demais")
            self._estados.move_to_end(conversa_id)
            while len(self._estados) > MAXIMO_CONVERSAS:
                self._estados.popitem(last=False)
            estado = self._estados[conversa_id]
            resposta = responder(mensagem, ContextoAgente(conversa_id, semente, (), estado))
            corpo = {"texto": resposta.texto, **_extras(resposta, estado)}
            return json.dumps(corpo).encode()  # ainda com o cadeado: o estado pode mudar


def _extras(resposta: RespostaAgente, estado: dict[str, Any]) -> dict[str, Any]:
    return {"chamadas": [vars(chamada) for chamada in resposta.chamadas], "estado": estado}


def _completar(dados: Any) -> bytes:
    """Não guarda nada: refaz o atendimento, que é determinístico, com as falas do cliente."""
    mensagens = dados.get("messages") if isinstance(dados, dict) else None
    if not isinstance(mensagens, list) or not mensagens:
        raise _Recusa(400, "o campo messages é obrigatório e deve ser uma lista")
    if dados.get("stream"):
        raise _Recusa(400, "stream não é aceito")
    falas = [_texto(m, "content") for m in mensagens if _texto(m, "role") == "user"]
    if mensagens[-1]["role"] != "user":
        raise _Recusa(400, "a última mensagem deve ser do cliente, com role user")
    estado: dict[str, Any] = {}
    for fala in falas:
        resposta = responder(fala, ContextoAgente("", 0, (), estado))
    escolha = {
        "index": 0,
        "message": {"role": "assistant", "content": resposta.texto},
        "finish_reason": "stop",
    }
    # Sem `usage`: não há LLM, e o Crivo leria zero como sinal de que a conversa foi cortada.
    corpo = {
        "id": "chatcmpl-lanchonete",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": MODELO,
        "choices": [escolha],
        "crivo": _extras(resposta, estado),
    }
    return json.dumps(corpo).encode()


def _texto(dados: Any, campo: str) -> str:
    valor = dados.get(campo) if isinstance(dados, dict) else None
    if not isinstance(valor, str):
        raise _Recusa(400, f"o campo {campo} é obrigatório e deve ser um texto")
    return valor


class _Servidor(ThreadingHTTPServer):
    daemon_threads = True
    # No Windows, esta opção deixaria dois servidores na mesma porta.
    allow_reuse_address = os.name != "nt"

    def __init__(self, porta: int) -> None:
        self.conversas = _Conversas()
        super().__init__((ENDERECO, porta), _Atendimento)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Só o tipo do erro: a mensagem poderia ter parte da conversa."""
        erro = sys.exception()
        if not isinstance(erro, OSError):  # OSError é o cliente que desistiu ou demorou
            print(f"Falha ao atender um pedido: {type(erro).__name__}", file=sys.stderr)


class _Atendimento(BaseHTTPRequestHandler):
    server: _Servidor
    timeout = 10  # segundos à espera do cliente
    _lido = False

    def log_message(self, format: str, *args: Any) -> None:
        """Nada vai para o log."""

    def do_GET(self) -> None:
        self._responder(404, _erro("rota desconhecida"))

    def do_POST(self) -> None:
        rotas = {"/responder": self._http, "/v1/chat/completions": _completar}
        try:
            rota = rotas.get(self.path)
            if rota is None:
                raise _Recusa(404, "rota desconhecida")
            codigo, corpo = 200, rota(self._ler_json())
        except _Recusa as erro:
            codigo, corpo = erro.codigo, _erro(str(erro))
        self._responder(codigo, corpo)
        if codigo != 200:
            self._esvaziar()

    def _http(self, dados: Any) -> bytes:
        turno = dados.get("turno") if isinstance(dados, dict) else None
        if type(turno) is not int or turno < 1:
            raise _Recusa(400, "o campo turno é obrigatório e deve ser um inteiro a partir de 1")
        semente = _texto(dados, "semente")
        if not (semente.isascii() and semente.isdigit() and len(semente) <= 20):
            raise _Recusa(400, "o campo semente deve ter só dígitos")
        return self.server.conversas.responder(
            _texto(dados, "conversa_id"), turno, _texto(dados, "mensagem"), int(semente)
        )

    def _ler_json(self) -> Any:
        tamanho = self.headers.get("Content-Length", "")
        if not (tamanho.isascii() and tamanho.isdigit()):
            raise _Recusa(400, "o cabeçalho Content-Length é obrigatório")
        if len(tamanho) > 10 or int(tamanho) > LIMITE_CORPO:
            raise _Recusa(413, f"o corpo passa de {LIMITE_CORPO} bytes")
        dados = self.rfile.read(int(tamanho))
        self._lido = True
        try:
            return json.loads(dados)
        except (ValueError, RecursionError):
            raise _Recusa(400, "o corpo não é um JSON válido") from None

    def _esvaziar(self) -> None:
        """Descarta parte do corpo recusado: fechar com dados por ler derrubaria a resposta."""
        if self._lido:
            return
        self.connection.settimeout(1)
        for _ in range(64):
            if not self.rfile.read1(LIMITE_CORPO // 4):
                return

    def _responder(self, codigo: int, corpo: bytes) -> None:
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)
        self.wfile.flush()


def _erro(mensagem: str) -> bytes:
    return json.dumps({"erro": mensagem}).encode()


def criar_servidor(porta: int = 8010) -> ThreadingHTTPServer:
    """Pronto para `serve_forever`. A porta 0 escolhe uma livre, em `server_port`."""
    return _Servidor(porta)


app = typer.Typer(add_completion=False, pretty_exceptions_enable=False, rich_markup_mode=None)


@app.command(cls=Comando)
def servir(
    porta: Annotated[
        int, typer.Option(min=0, max=65535, help="Porta em 127.0.0.1. 0 escolhe uma livre.")
    ] = 8010,
) -> None:
    """Serve a lanchonete fictícia na própria máquina, até o Ctrl+C."""
    try:
        servidor = criar_servidor(porta)
    except OSError:
        typer.echo(f"Não foi possível usar a porta {porta}. Escolha outra em --porta.", err=True)
        raise typer.Exit(1) from None
    base = f"http://{ENDERECO}:{servidor.server_port}"
    try:
        typer.echo(f"HTTP do Crivo: {base}/responder")
        typer.echo(f"API compatível com OpenAI: {base}/v1")
        typer.echo("Ctrl+C encerra.")
        sys.stdout.flush()
        servidor.serve_forever()
    except KeyboardInterrupt:
        typer.echo("Servidor encerrado.")
    finally:
        servidor.server_close()


if __name__ == "__main__":
    for _saida in (sys.stdout, sys.stderr):
        _saida.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(executar_app(app))
