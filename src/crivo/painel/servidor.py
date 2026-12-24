"""Soquete preso a 127.0.0.1 e o Uvicorn sobre ele."""

import socket
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import uvicorn
    from starlette.types import ASGIApp

ENDERECO = "127.0.0.1"  # sem opção para mudar: o painel não tem senha
_ESPERA_AO_SAIR_S = 3


class ErroPainel(Exception):
    pass


def abrir_soquete(porta: int) -> socket.socket:
    """Já escutando, para a porta ocupada virar mensagem nossa. Porta 0 escolhe uma livre."""
    soquete = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            # Sem isto, outro programa poderia abrir a mesma porta e receber os pedidos.
            soquete.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # Permite reabrir logo depois de fechar. Não permite dois ao mesmo tempo.
            soquete.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        soquete.bind((ENDERECO, porta))
        soquete.listen()
    except OSError:
        soquete.close()
        raise ErroPainel(
            f"A porta {porta} está ocupada ou é reservada pelo sistema. Se o painel já estiver "
            "aberto, use-o; se não, escolha outra com --porta, ou --porta 0 para uma livre."
        ) from None
    return soquete


def criar_servidor(app: "ASGIApp") -> "uvicorn.Server":
    """Quem chama entrega o soquete: `criar_servidor(app).run(sockets=[soquete])`."""
    import uvicorn  # pesado, e a CLI inteira importa este módulo

    return uvicorn.Server(
        uvicorn.Config(
            app,
            http="h11",
            ws="none",
            lifespan="off",
            log_config=None,
            log_level="critical",
            access_log=False,
            server_header=False,
            proxy_headers=False,
            timeout_graceful_shutdown=_ESPERA_AO_SAIR_S,
        )
    )
