"""Monta o painel: modelos, arquivos estáticos, páginas de erro e as partes."""

import mimetypes
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from sqlalchemy import Engine
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as EsperaEsgotada
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.staticfiles import StaticFiles

from crivo.banco.conexao import ErroBanco
from crivo.banco.leitura import _limpar
from crivo.painel.seguranca import PedidoRecusado, Protecao

PASTA = Path(__file__).parent
_NAO_ENCONTRADA = PedidoRecusado(
    404,
    "Página não encontrada",
    "O endereço pode estar incompleto, ou o que ele mostrava não existe neste banco.",
)
_SEM_BANCO = PedidoRecusado(
    503,
    "O banco não respondeu",
    "Confira se o PostgreSQL está no ar, com `docker compose up -d --wait`, e recarregue a página.",
)


class NaoEncontrado(Exception):
    """O que a página pediu não existe. Vira a página 404."""


def _criar_modelos() -> Environment:
    modelos = Environment(
        loader=FileSystemLoader(PASTA / "modelos"),
        autoescape=True,  # sempre, e não pela extensão do arquivo
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    # Para texto de conversa ou de cenário: tira controle e inversão de direção. O escape de HTML
    # não depende dele.
    modelos.filters["texto"] = _limpar
    return modelos


def pagina(
    request: Request, modelo: str, *, status: int = 200, aviso: str | None = None, **dados: Any
) -> HTMLResponse:
    """Desenha um modelo. `aviso` vai na faixa fixa do topo."""
    modelos: Environment = request.app.state.modelos
    html = modelos.get_template(modelo).render(caminho=request.url.path, aviso=aviso, **dados)
    # Meio par substituto não existe em UTF-8 e derrubaria a página inteira.
    return HTMLResponse(html.encode("utf-8", "replace"), status)


def _pagina_de_erro(request: Request, erro: PedidoRecusado) -> Response:
    return pagina(
        request, "erro.html", status=erro.status, titulo=erro.titulo, mensagem=erro.mensagem
    )


async def _recusado(request: Request, erro: PedidoRecusado) -> Response:
    return _pagina_de_erro(request, erro)


async def _nao_encontrado(request: Request, _erro: Exception) -> Response:
    return _pagina_de_erro(request, _NAO_ENCONTRADA)


async def _sem_banco(request: Request, _erro: Exception) -> Response:
    return _pagina_de_erro(request, _SEM_BANCO)


async def _erro_http(request: Request, erro: HTTPException) -> Response:
    if erro.status_code == 404:
        return _pagina_de_erro(request, _NAO_ENCONTRADA)
    recusa = PedidoRecusado(
        erro.status_code, "Pedido não aceito", "Volte e use os links e botões da página."
    )
    resposta = _pagina_de_erro(request, recusa)
    resposta.headers.update(erro.headers or {})
    return resposta


def criar_app(motor: Engine, porta: int) -> FastAPI:
    """O painel para `127.0.0.1:porta`. As partes leem o banco por `request.app.state.motor`."""
    # As partes usam `pagina` e `NaoEncontrado`, deste módulo.
    from crivo.painel import comparacoes, execucoes, rotulagem, rotulagem_par

    # O Windows lê os tipos do registro, que pode dizer que .js é texto; com nosniff, não rodaria.
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    mimetypes.add_type("image/svg+xml", ".svg")

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.state.motor = motor
    app.state.modelos = _criar_modelos()
    app.add_middleware(Protecao, porta=porta, pagina_de_erro=_pagina_de_erro)
    app.add_exception_handler(PedidoRecusado, _recusado)
    app.add_exception_handler(NaoEncontrado, _nao_encontrado)
    # Só endereço e parâmetros passam pela validação do FastAPI, como um id malformado.
    app.add_exception_handler(RequestValidationError, _nao_encontrado)
    app.add_exception_handler(HTTPException, _erro_http)
    # Os outros erros do SQLAlchemy são defeito do painel, e não falta do banco.
    for queda in (ErroBanco, OperationalError, InterfaceError, EsperaEsgotada):
        app.add_exception_handler(queda, _sem_banco)
    app.mount("/estaticos", StaticFiles(directory=PASTA / "estaticos"))
    for parte in (execucoes, comparacoes, rotulagem, rotulagem_par):
        app.include_router(parte.rotas)
    return app
