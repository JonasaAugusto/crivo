"""Ctrl+C e pedidos de encerramento viram uma parada ordenada, sem cortar uma gravação ao meio."""

import os
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress

_SAIDA_DE_ERRO = 2
# Só ASCII: escrito direto no terminal, sem passar pela conversão de acentos.
_AVISO = b"\nInterrompendo... Repita para sair na hora.\n"


@contextmanager
def parada_ordenada() -> Iterator[threading.Event]:
    """Entrega um evento acionado pelo primeiro sinal. O segundo encerra o processo com 130.

    Sair na hora é seguro: a retomada cobre até a morte forçada. Só pode ser usado na thread
    principal, a única que recebe sinais em Python.
    """
    parar = threading.Event()
    recebido = False

    def tratar(_numero: int, _quadro: object) -> None:
        # Pode rodar entre duas instruções quaisquer: não usa o banco nem print, cujo cadeado o
        # próprio código interrompido pode estar segurando.
        nonlocal recebido
        if recebido:
            os._exit(130)
        recebido = True
        parar.set()
        with suppress(OSError):
            os.write(_SAIDA_DE_ERRO, _AVISO)

    sinais = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):  # Ctrl+Break, no Windows
        sinais.append(signal.SIGBREAK)
    # Quem iniciou o Crivo ignorando um sinal, como faz o shell com `&`, continua ignorando.
    sinais = [numero for numero in sinais if signal.getsignal(numero) is not signal.SIG_IGN]
    anteriores = {}
    try:
        for numero in sinais:
            anteriores[numero] = signal.signal(numero, tratar)
        yield parar
    finally:
        for numero, anterior in anteriores.items():
            signal.signal(numero, anterior)
