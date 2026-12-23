"""Envia um Ctrl+C de verdade ao console de outro processo, no Windows.

Roda em um processo à parte, que troca de console: assim, o pytest e o terminal de quem o chamou
não recebem o sinal. Uso: python enviar_ctrl_c.py PID
"""

import ctypes
import sys

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


def conferir(resultado: int, acao: str) -> None:
    if not resultado:
        sys.exit(f"{acao} falhou com o código {ctypes.get_last_error()} do Windows")


k32.FreeConsole()
conferir(k32.AttachConsole(int(sys.argv[1])), "AttachConsole")
# Este processo passa a fazer parte do console e ignora o próprio sinal.
conferir(k32.SetConsoleCtrlHandler(None, True), "SetConsoleCtrlHandler")
conferir(k32.GenerateConsoleCtrlEvent(0, 0), "GenerateConsoleCtrlEvent")
