"""Inicia um processo e garante o fim dele e de tudo que ele criar.

No Windows, um Job Object encerra a árvore mesmo quando o Crivo morre à força. Em POSIX, a
árvore é um grupo de processos, e quem percebe a morte do Crivo é o próprio processo criado
(ver `crivo.processo_agente`).
"""

import os
import signal
import subprocess
import sys
import threading

ESPERA_FIM = 5.0


def comando_python(modulo: str) -> tuple[list[str], dict[str, str]]:
    """Argumentos e ambiente para rodar `modulo` com o mesmo interpretador do Crivo.

    As variáveis `CRIVO_*` ficam de fora: o processo não precisa da senha do banco.
    """
    ambiente = {n: v for n, v in os.environ.items() if not n.upper().startswith("CRIVO_")}
    executavel = sys.executable
    if sys.platform == "win32" and sys._base_executable != sys.executable:
        # O python.exe do venv é um lançador que cria outro processo. Assim, como faz o
        # multiprocessing, o PID é o do interpretador e os pacotes do venv continuam visíveis.
        executavel = sys._base_executable
        ambiente["__PYVENV_LAUNCHER__"] = sys.executable
    # -P: um arquivo da pasta atual não pode se passar por módulo do Python na partida.
    return [executavel, "-P", "-m", modulo], ambiente


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _KILL_ON_JOB_CLOSE = 0x2000
    _LIMITES_ESTENDIDOS = 9

    class _LimitesBasicos(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _Limites(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _LimitesBasicos),
            ("IoInfo", ctypes.c_ulonglong * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL

    def _erro_windows(acao: str) -> OSError:
        return OSError(f"não foi possível {acao} (código {ctypes.get_last_error()} do Windows)")

    def _criar_job() -> int:
        job = _k32.CreateJobObjectW(None, None)
        if not job:
            raise _erro_windows("criar o Job Object")
        limites = _Limites()
        limites.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        if not _k32.SetInformationJobObject(
            job, _LIMITES_ESTENDIDOS, ctypes.byref(limites), ctypes.sizeof(limites)
        ):
            erro = _erro_windows("configurar o Job Object")
            _k32.CloseHandle(job)
            raise erro
        return job


class ArvoreProcessos:
    """Processo com stdin e stdout em pipe; a saída de erro é a do Crivo.

    Em Linux, a thread que cria a árvore precisa viver tanto quanto ela: o sinal de morte do pai
    acompanha a thread, não o processo.
    """

    processo: "subprocess.Popen[bytes]"

    def __init__(self, argumentos: list[str], *, ambiente: dict[str, str]) -> None:
        self._cadeado = threading.Lock()
        self._morta = False
        self._job: int | None = None
        if sys.platform == "win32":
            self._job = _criar_job()
            # Grupo próprio: o Ctrl+C do terminal não chega ao agente.
            opcoes = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        else:
            opcoes = {"start_new_session": True}
        try:
            self.processo = subprocess.Popen(  # noqa: S603
                argumentos,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=ambiente,
                **opcoes,
            )
        except BaseException:
            self._fechar_job()
            raise
        if sys.platform == "win32" and not _k32.AssignProcessToJobObject(
            self._job, int(self.processo._handle)
        ):
            # Sem o Job não há garantia de encerramento: melhor não seguir.
            erro = _erro_windows("proteger o processo do agente")
            self.processo.kill()
            self.processo.wait(ESPERA_FIM)
            self.processo.stdin.close()
            self.processo.stdout.close()
            self._fechar_job()
            raise erro

    def _fechar_job(self) -> None:
        if self._job is not None:
            _k32.CloseHandle(self._job)
            self._job = None

    def matar(self) -> None:
        """Encerra a árvore e espera o processo principal terminar.

        Pode ser chamado mais de uma vez e de qualquer thread.
        """
        with self._cadeado:
            if self._morta:
                return
            if sys.platform == "win32":
                # Se TerminateJobObject falhar, fechar o último handle também encerra a árvore.
                _k32.TerminateJobObject(self._job, 1)
                self._fechar_job()
            else:
                try:
                    os.killpg(self.processo.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # O macOS responde assim quando só restam processos já terminados.
                    if self.processo.poll() is None:
                        raise
            self.processo.wait(ESPERA_FIM)
            self._morta = True
