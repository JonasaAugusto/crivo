"""Proteção do painel, que não tem senha: quem pode pedir, o que pode mandar e o que roda na tela.

Vale para toda rota, porque fica antes delas. Uma tela nova não precisa lembrar de nada.
"""

import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CORPO_MAXIMO = 16 * 1024
CAMPOS_MAXIMOS = 50
_CRIVO = Path(__file__).parents[1]
_FORMULARIO = "application/x-www-form-urlencoded"
_CABECALHOS = {
    "Content-Security-Policy": "; ".join(
        (
            "default-src 'none'",
            "script-src 'self'",
            "style-src 'self'",
            "connect-src 'self'",
            "img-src 'self'",
            "form-action 'self'",
            "base-uri 'none'",
            "frame-ancestors 'none'",
        )
    ),
    "X-Content-Type-Options": "nosniff",
    # Com `no-referrer`, o navegador mandaria `Origin: null` nos formulários do próprio painel.
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


class PedidoRecusado(Exception):
    """Vira a página de erro. A mensagem é do Crivo e nunca repete o que foi recebido."""

    def __init__(self, status: int, titulo: str, mensagem: str) -> None:
        super().__init__(titulo)
        self.status = status
        self.titulo = titulo
        self.mensagem = mensagem


PaginaDeErro = Callable[[Request, PedidoRecusado], Response]


class Protecao:
    """Camada ASGI que envolve o painel inteiro."""

    def __init__(self, app: ASGIApp, *, porta: int, pagina_de_erro: PaginaDeErro) -> None:
        self._app = app
        self._pagina_de_erro = pagina_de_erro
        self._hosts = {f"{nome}:{porta}" for nome in ("127.0.0.1", "localhost")}
        if porta == 80:  # o navegador omite a porta padrão
            self._hosts |= {"127.0.0.1", "localhost"}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        comecou = False

        async def enviar(mensagem: Message) -> None:
            nonlocal comecou
            if mensagem["type"] == "http.response.start":
                comecou = True
                cabecalhos = MutableHeaders(scope=mensagem)
                cabecalhos.update(_CABECALHOS)
                # Conversa não fica guardada no navegador; estático é conferido a cada uso.
                estatico = scope["path"].startswith("/estaticos/") and mensagem["status"] < 400
                cabecalhos["Cache-Control"] = "no-cache" if estatico else "no-store"
            await send(mensagem)

        try:
            self._conferir_origem(scope)
            if scope["method"] not in ("GET", "HEAD"):
                receive = await _ler_antes(scope, receive)
            await self._app(scope, receive, enviar)
        except PedidoRecusado as erro:
            await self._pagina_de_erro(Request(scope), erro)(scope, receive, enviar)
        except Exception as erro:
            _anotar(erro)
            if comecou:
                raise
            recusa = PedidoRecusado(
                500,
                "Algo deu errado no painel",
                "O erro foi anotado no terminal em que o painel está aberto. Recarregue a página "
                "para tentar de novo.",
            )
            await self._pagina_de_erro(Request(scope), recusa)(scope, receive, enviar)

    def _conferir_origem(self, scope: Scope) -> None:
        cabecalhos = Headers(scope=scope)
        hosts, origens = cabecalhos.getlist("host"), cabecalhos.getlist("origin")
        # Um site pode apontar o próprio nome para 127.0.0.1 e ler o painel como se fosse dele.
        if len(hosts) != 1 or hosts[0].lower() not in self._hosts:
            raise PedidoRecusado(
                400,
                "Endereço não reconhecido",
                "Abra o painel pelo endereço que o comando mostrou no terminal.",
            )
        exige = scope["method"] not in ("GET", "HEAD")
        if (exige or origens) and origens != [f"http://{hosts[0].lower()}"]:
            raise PedidoRecusado(
                403,
                "Pedido recusado",
                "Ele não saiu de uma página deste painel. Nada foi gravado.",
            )


def _anotar(erro: Exception) -> None:
    """Uma linha no terminal, sem o texto do erro, que pode trazer conversa, SQL ou senha."""
    trechos = traceback.extract_tb(erro.__traceback__)
    # O último do Crivo diz mais que o interior de uma biblioteca. Este arquivo está em todos.
    do_crivo = [t for t in trechos if _CRIVO in Path(t.filename).parents and t.name != "__call__"]
    trecho = (do_crivo or trechos)[-1]
    onde = f"{Path(trecho.filename).name}, linha {trecho.lineno}"
    print(f"Erro no painel: {type(erro).__name__} em {onde}.", file=sys.stderr, flush=True)


async def _ler_antes(scope: Scope, receive: Receive) -> Receive:
    """Lê o corpo até o limite antes de qualquer rota, e o entrega de novo a ela."""
    cabecalhos = Headers(scope=scope)
    tipo = cabecalhos.get("content-type", "").partition(";")[0].strip().lower()
    if tipo != _FORMULARIO:
        raise PedidoRecusado(
            415, "Formato não aceito", "O painel só recebe os formulários das próprias páginas."
        )
    grande = PedidoRecusado(
        413, "Texto grande demais", "Diminua o texto e envie de novo. Nada foi gravado."
    )
    declarado = cabecalhos.get("content-length", "0")
    if not declarado.isdecimal() or int(declarado) > CORPO_MAXIMO:
        raise grande
    corpo = b""
    continua = True
    while continua:
        mensagem = await receive()
        if mensagem["type"] == "http.disconnect":
            raise PedidoRecusado(400, "Pedido incompleto", "Envie de novo. Nada foi gravado.")
        corpo += mensagem.get("body", b"")
        if len(corpo) > CORPO_MAXIMO:
            raise grande
        continua = mensagem.get("more_body", False)
    entregue = False

    async def receber() -> Message:
        nonlocal entregue
        if entregue:
            return await receive()
        entregue = True
        return {"type": "http.request", "body": corpo, "more_body": False}

    return receber


async def ler_formulario(request: Request) -> dict[str, str]:
    """Campos do formulário, inclusive os vazios. Campo repetido é erro.

    Use como `Depends(ler_formulario)` em uma rota `def`: só a leitura fica no laço do servidor,
    e a rota, que consulta o banco, roda em outra thread.
    """
    try:
        campos = parse_qs(
            (await request.body()).decode("ascii"),
            keep_blank_values=True,
            errors="strict",
            max_num_fields=CAMPOS_MAXIMOS,
        )
    except ValueError:
        campos = None
    if campos is None or any(len(valores) != 1 for valores in campos.values()):
        raise PedidoRecusado(
            400, "Formulário inválido", "Volte, recarregue a página e envie de novo."
        )
    return {nome: valores[0] for nome, valores in campos.items()}
