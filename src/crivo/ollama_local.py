"""Um modelo do Ollama desta máquina, sozinho na memória, enquanto o juiz trabalha.

Só conversa com a própria máquina, só usa modelo que já foi baixado e nunca descarrega o modelo de
outro trabalho.
"""

import ctypes
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import httpcore

from crivo.rede import (
    Destino,
    DestinoRecusado,
    ErroRede,
    Limites,
    Politica,
    _conferir_resposta,
    _Controle,
    _grande_demais,
    _ler_json,
    _Rede,
    enviar_json,
)

GIB = 1024**3
LIVRE_PARA_COMECAR = 6 * GIB
LIVRE_PARA_SEGUIR = 2 * GIB
ESPERA = 900  # segundos por outro modelo; sem uso, o Ollama descarrega em 5 minutos
ESPERA_SAIDA = 60
INTERVALO = 2.0
_LIMITES = Limites(prazo=30)


class ErroOllama(Exception):
    """O juiz não pode usar o Ollama agora. A mensagem está pronta para o usuário."""


class ModeloUnico:
    """`with ModeloUnico(url, modelo) as m`: entra sozinho e sai descarregado.

    A saída descarrega também depois de erro ou de Ctrl+C.
    """

    def __init__(
        self,
        url: str,
        modelo: str,
        *,
        espera: float = ESPERA,
        espera_saida: float = ESPERA_SAIDA,
        intervalo: float = INTERVALO,
        memoria_livre: Callable[[], int] | None = None,
    ) -> None:
        """`url` é a mesma da configuração do juiz, terminada ou não em /v1."""
        try:
            base = Politica().conferir(url)
        except DestinoRecusado:
            base = None
        if base is None or base.esquema != "http":
            raise ErroOllama(
                "o juiz só usa o Ollama da própria máquina, como em http://127.0.0.1:11434/v1."
            )
        _recusar_nuvem(modelo, "cloud" in modelo.lower())
        self._raiz = Destino(base.esquema, base.host, base.porta, "")
        self._modelo = modelo
        self._espera = espera
        self._espera_saida = espera_saida
        self._intervalo = intervalo
        self._memoria_livre = memoria_livre or memoria_livre_agora
        self.digest = ""  # preenchido ao entrar

    def __enter__(self) -> Self:
        self.digest = self._conferir_modelo()
        self._esperar_vez()
        livre = self._memoria_livre()
        if livre < LIVRE_PARA_COMECAR:
            raise ErroOllama(
                f"há {livre / GIB:.1f} GB de memória livre, e o juiz só começa com "
                f"{LIVRE_PARA_COMECAR // GIB} GB. Feche algum programa e tente de novo."
            )
        return self

    def __exit__(
        self,
        tipo: type[BaseException] | None,
        erro: BaseException | None,
        rastro: TracebackType | None,
    ) -> None:
        try:
            self._descarregar()
        except (ErroOllama, ErroRede) as falha:
            if erro is None:
                raise
            # O erro que tirou do bloco é o que importa; o outro só é acrescentado.
            erro.add_note(f"Além disso, {falha}")

    def folga(self) -> bool:
        """Falso quando a memória livre está perto do fim, e o lote deve parar."""
        return self._memoria_livre() >= LIVRE_PARA_SEGUIR

    def _conferir_modelo(self) -> str:
        achado = next(
            (m for m in self._listar("/api/tags") if self._modelo in _nomes(m)),
            None,
        )
        if achado is None:
            raise ErroOllama(
                f"o modelo {self._modelo} não está nesta máquina. Para baixar: "
                f"ollama pull {self._modelo}"
            )
        _recusar_nuvem(self._modelo, bool(achado.get("remote_model") or achado.get("remote_host")))
        digest = achado.get("digest")
        if not isinstance(digest, str) or not digest:
            raise ErroOllama("o Ollama não informou o digest do modelo.")
        return digest.removeprefix("sha256:")

    def _esperar_vez(self) -> None:
        """Espera até não haver nenhum modelo, nem o nosso: ele pode estar em outro trabalho."""
        fim = time.monotonic() + self._espera
        while carregados := self._listar("/api/ps"):
            if time.monotonic() >= fim:
                nomes = ", ".join(sorted({nome for m in carregados for nome in _nomes(m)}))
                raise ErroOllama(
                    f"o Ollama continua com outro trabalho na memória ({nomes}). Nada foi "
                    "descarregado. Tente de novo quando ele terminar."
                )
            time.sleep(self._intervalo)

    def _descarregar(self) -> None:
        fim = time.monotonic() + self._espera_saida
        while True:
            enviar_json(
                self._em("/api/generate"),
                {"model": self._modelo, "keep_alive": 0},
                politica=Politica(),
                limites=_LIMITES,
            )
            if not any(self._modelo in _nomes(m) for m in self._listar("/api/ps")):
                return
            if time.monotonic() >= fim:
                raise ErroOllama(
                    f"o modelo {self._modelo} continuou na memória. Para tirar: "
                    f"ollama stop {self._modelo}"
                )
            time.sleep(self._intervalo)

    def _em(self, caminho: str) -> Destino:
        return Destino(self._raiz.esquema, self._raiz.host, self._raiz.porta, caminho)

    def _listar(self, caminho: str) -> list[dict[str, Any]]:
        destino = self._em(caminho)
        dados = _ler(destino)
        modelos = dados.get("models") if isinstance(dados, dict) else None
        if not isinstance(modelos, list) or not all(isinstance(m, dict) for m in modelos):
            raise ErroOllama(f"o que respondeu em {destino.servidor} não parece ser o Ollama.")
        return modelos


def _nomes(modelo: dict[str, Any]) -> set[str]:
    """O Ollama aceita o nome sem a etiqueta quando ela é latest."""
    nomes = {n for n in (modelo.get("name"), modelo.get("model")) if isinstance(n, str)}
    return nomes | {n.removesuffix(":latest") for n in nomes}


def _recusar_nuvem(modelo: str, remoto: bool) -> None:
    if remoto:
        # O Ollama local repassa esses modelos para os servidores dele.
        raise ErroOllama(f"o modelo {modelo} roda na nuvem do Ollama, e não nesta máquina.")


def _ler(destino: Destino) -> Any:
    """GET com as mesmas proteções de `rede.enviar_json`: só local, com prazo e tamanho."""
    destino = Politica().conferir(str(destino))
    controle = _Controle(_LIMITES.prazo, None)
    url = httpcore.URL(
        scheme=destino.esquema, host=destino.host, port=destino.porta, target=destino.caminho
    )
    cabecalhos = {
        "Host": destino.servidor,
        "User-Agent": "crivo",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    try:
        with (
            httpcore.ConnectionPool(network_backend=_Rede(destino, controle)) as conexoes,
            conexoes.stream("GET", url, headers=cabecalhos) as resposta,
        ):
            _conferir_resposta(resposta, destino, _LIMITES.resposta)
            dados = bytearray()
            for parte in resposta.iter_stream():
                dados += parte
                if len(dados) > _LIMITES.resposta:
                    raise _grande_demais(destino, _LIMITES.resposta)
    except (httpcore.NetworkError, httpcore.ProtocolError):
        raise ErroRede(f"a conexão com {destino.servidor} caiu.", passageiro=True) from None
    return _ler_json(bytes(dados), destino, None)


class _MemoriaWindows(ctypes.Structure):
    """MEMORYSTATUSEX, da API do Windows."""

    _fields_ = (
        ("tamanho", ctypes.c_uint32),
        ("uso_pct", ctypes.c_uint32),
        ("total", ctypes.c_uint64),
        ("livre", ctypes.c_uint64),
        ("total_pagina", ctypes.c_uint64),
        ("livre_pagina", ctypes.c_uint64),
        ("total_virtual", ctypes.c_uint64),
        ("livre_virtual", ctypes.c_uint64),
        ("livre_estendida", ctypes.c_uint64),
    )


def memoria_livre_agora() -> int:
    """Bytes de memória RAM que um programa novo pode usar."""
    if sys.platform == "win32":
        memoria = _MemoriaWindows(tamanho=ctypes.sizeof(_MemoriaWindows))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memoria)):
            return memoria.livre
    else:
        try:
            return _ler_meminfo(Path("/proc/meminfo").read_text(encoding="ascii"))
        except (OSError, ValueError):
            pass
    # Sem saber quanto há, começar seria arriscar a máquina.
    raise ErroOllama("não foi possível saber quanta memória está livre.")


def _ler_meminfo(texto: str) -> int:
    for linha in texto.splitlines():
        nome, _, valor = linha.partition(":")
        if nome == "MemAvailable":
            return int(valor.split()[0]) * 1024
    raise ValueError("MemAvailable")
