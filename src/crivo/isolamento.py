"""Roda o agente testado em outro processo, com tempo limite por pedido.

Uma thread presa não pode ser encerrada em Python; um processo pode. Isto isola falhas, não é
segurança: o agente continua com as permissões do usuário.
"""

import json
import math
import subprocess
import threading
from contextlib import suppress
from os import getpid
from typing import Any

from crivo.adaptadores import ErroConfiguracaoAgente, ErroDoAgente, _conferir_resposta
from crivo.arvore_processos import ArvoreProcessos, comando_python
from crivo.contratos import ChamadaFerramenta, RespostaAgente, SessaoAgente, Turno, Uso
from crivo.processo_agente import LIMITE_LINHA, codificar

ESPERA_NORMAL = 1.0
_INVALIDA = "o processo do agente enviou uma resposta inválida"
_CORTADO = "o processo do agente foi encerrado pelo Crivo"


class TempoEsgotado(Exception):
    """O agente não respondeu no prazo e o processo dele foi encerrado."""


class AgenteEncerrou(Exception):
    """O processo do agente terminou, ou foi encerrado, sem responder."""


def _segundos(tempo: float) -> str:
    return f"{tempo:g} s".replace(".", ",")


class _Processo:
    """Um processo do agente. Depois do primeiro motivo de fim, todo pedido falha na hora."""

    def __init__(self) -> None:
        argumentos, ambiente = comando_python("crivo.processo_agente")
        self._arvore = ArvoreProcessos(argumentos, ambiente=ambiente)
        # Decide, sem empate, se um pedido terminou com resposta ou com o fim do processo.
        self._cadeado = threading.Lock()
        self._motivo: Exception | None = None
        self._pedido = 0
        self._em_andamento = False

    @property
    def vivo(self) -> bool:
        return self._motivo is None and self._arvore.processo.poll() is None

    def derrubar(self, motivo: Exception) -> None:
        with self._cadeado:
            self._motivo = self._motivo or motivo
        self._arvore.matar()

    def _vencer(self, pedido: int, tempo: float) -> None:
        with self._cadeado:
            if self._pedido != pedido or not self._em_andamento:
                return  # a resposta chegou antes: o processo continua valendo
            self._motivo = self._motivo or TempoEsgotado(
                f"o agente não respondeu em {_segundos(tempo)}"
            )
        self._arvore.matar()

    def _conferir_motivo(self) -> None:
        if self._motivo is not None:
            raise type(self._motivo)(*self._motivo.args)

    def pedir(self, corpo: dict[str, Any], tempo: float) -> Any:
        """Envia um pedido e devolve o `ok`. O prazo cobre escrever, processar e ler."""
        with self._cadeado:
            self._conferir_motivo()
            self._pedido += 1
            self._em_andamento = True
            pedido = self._pedido
        # Matar a árvore desbloqueia tanto a leitura quanto a escrita.
        temporizador = threading.Timer(tempo, self._vencer, (pedido, tempo))
        temporizador.daemon = True
        temporizador.start()
        try:
            linha = self._trocar(codificar(corpo))
            with self._cadeado:
                self._em_andamento = False
                self._conferir_motivo()
        except (TempoEsgotado, AgenteEncerrou):
            self._arvore.matar()  # espera o fim, se outra thread ainda estiver matando
            raise
        except BaseException:
            # Um pedido pela metade deixaria a próxima resposta fora de ordem.
            self.derrubar(AgenteEncerrou(_CORTADO))
            raise
        finally:
            temporizador.cancel()
        return self._abrir_envelope(linha)

    def _trocar(self, linha: bytes) -> bytes:
        canal = self._arvore.processo
        resposta = b""
        with suppress(OSError):  # canal quebrado: o processo terminou
            canal.stdin.write(linha)
            canal.stdin.flush()
            resposta = canal.stdout.readline(LIMITE_LINHA + 1)
        if len(resposta) > LIMITE_LINHA:
            self.derrubar(AgenteEncerrou(f"{_INVALIDA}: passa de {LIMITE_LINHA // 1024**2} MiB"))
        elif not resposta.endswith(b"\n"):
            self.derrubar(AgenteEncerrou(self._explicar_fim()))
        return resposta

    def _explicar_fim(self) -> str:
        try:
            codigo = self._arvore.processo.wait(ESPERA_NORMAL)
        except subprocess.TimeoutExpired:
            return "o processo do agente fechou o canal com o Crivo"
        return f"o processo do agente terminou com o código {codigo}"

    def _abrir_envelope(self, linha: bytes) -> Any:
        try:
            envelope = json.loads(linha)
            if envelope.keys() == {"ok"}:
                return envelope["ok"]
            tipo, mensagem = envelope["erro"]["tipo"], envelope["erro"]["mensagem"]
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise self.recusar_resposta() from None
        if tipo == "configuracao":
            raise ErroConfiguracaoAgente(str(mensagem))
        raise ErroDoAgente(str(mensagem))

    def recusar_resposta(self) -> AgenteEncerrou:
        """Quem quebra o protocolo não é confiável para o próximo pedido."""
        erro = AgenteEncerrou(_INVALIDA)
        self.derrubar(erro)
        return erro

    def terminar(self) -> None:
        """Só para a thread dona. Dá um tempo curto para o fim normal."""
        if self.vivo:
            with suppress(OSError):
                self._arvore.processo.stdin.close()
            with suppress(subprocess.TimeoutExpired):
                self._arvore.processo.wait(ESPERA_NORMAL)
        self.descartar()

    def descartar(self) -> None:
        self.derrubar(AgenteEncerrou(_CORTADO))
        for canal in (self._arvore.processo.stdin, self._arvore.processo.stdout):
            with suppress(OSError):
                canal.close()


def _montar_turno(turno: Turno) -> dict[str, Any]:
    return {
        "papel": turno.papel,
        "texto": turno.texto,
        "chamadas": [{"nome": c.nome, "argumentos": c.argumentos} for c in turno.chamadas],
    }


def _ler_resposta(dados: Any) -> RespostaAgente:
    chamadas = tuple(ChamadaFerramenta(c["nome"], c["argumentos"]) for c in dados["chamadas"])
    uso = None if dados["uso"] is None else Uso(**dados["uso"])
    return _conferir_resposta(RespostaAgente(dados["texto"], chamadas, uso))


class _SessaoIsolada:
    def __init__(self, processo: _Processo, numero: int, tempo: float) -> None:
        self._processo = processo
        self._numero = numero
        self._tempo = tempo

    def _pedir(self, pedido: str, **campos: Any) -> Any:
        return self._processo.pedir(
            {"pedido": pedido, "sessao": self._numero, **campos}, self._tempo
        )

    def responder(self, mensagem: str, historico: tuple[Turno, ...]) -> RespostaAgente:
        dados = self._pedir(
            "responder", mensagem=mensagem, historico=[_montar_turno(t) for t in historico]
        )
        try:
            return _ler_resposta(dados)
        except (TypeError, KeyError, ValueError):
            raise self._processo.recusar_resposta() from None

    def encerrar(self) -> dict[str, Any]:
        estado = self._pedir("encerrar")
        if not isinstance(estado, dict):
            raise self._processo.recusar_resposta()
        return estado


class AgenteIsolado:
    """Agente em um processo próprio, reaproveitado entre conversas e renovado se travar ou cair.

    Para uso por uma única thread, que precisa viver tanto quanto o processo; só `matar` pode
    vir de outra. `matar` corta o que estiver em andamento, mas não impede um `abrir` posterior:
    quem quer parar de vez precisa também avisar a thread dona.
    """

    def __init__(
        self, referencia: str, *, tempo_turno: float = 60, tempo_inicio: float = 60
    ) -> None:
        for tempo in (tempo_turno, tempo_inicio):
            if not (math.isfinite(tempo) and 0 < tempo <= threading.TIMEOUT_MAX):
                raise ValueError("o tempo limite do agente deve ser maior que zero")
        self._referencia = referencia
        self._tempo_turno = tempo_turno
        self._tempo_inicio = tempo_inicio
        self._cadeado = threading.Lock()
        self._processo: _Processo | None = None
        self._cortes = 0
        self._sessoes = 0

    def iniciar(self) -> None:
        """Garante um processo com o agente carregado. Lança ErroConfiguracaoAgente."""
        if self._processo is not None and self._processo.vivo:
            return
        self._descartar()
        cortes = self._cortes
        try:
            processo = _Processo()
        except OSError as erro:
            raise ErroConfiguracaoAgente(f"Falha ao criar o processo do agente: {erro}") from erro
        with self._cadeado:
            self._processo = processo
            cortado = self._cortes != cortes
        try:
            if cortado:  # `matar` chegou enquanto o processo nascia
                raise AgenteEncerrou(_CORTADO)
            processo.pedir(
                {"pedido": "carregar", "referencia": self._referencia, "pai": getpid()},
                self._tempo_inicio,
            )
        except TempoEsgotado:
            self._descartar()
            raise ErroConfiguracaoAgente(
                f"O agente não terminou de carregar em {_segundos(self._tempo_inicio)}"
            ) from None
        except AgenteEncerrou as erro:
            self._descartar()
            if self._cortes != cortes:
                raise
            raise ErroConfiguracaoAgente(f"Falha ao carregar o agente: {erro}") from None
        except BaseException:
            self._descartar()
            raise

    def abrir(self, conversa_id: str, semente: int) -> SessaoAgente:
        self.iniciar()
        self._sessoes += 1
        sessao = _SessaoIsolada(self._processo, self._sessoes, self._tempo_turno)
        sessao._pedir("abrir", conversa_id=conversa_id, semente=semente)
        return sessao

    def matar(self) -> None:
        """Encerra o processo na hora e desbloqueia uma chamada em andamento."""
        with self._cadeado:
            self._cortes += 1
            processo = self._processo
        if processo is not None:
            processo.derrubar(AgenteEncerrou(_CORTADO))

    def fechar(self) -> None:
        """Deixa o agente terminar normalmente por até 1 s e depois encerra o que restar."""
        if self._processo is not None:
            self._processo.terminar()
        self._descartar()

    def _descartar(self) -> None:
        with self._cadeado:
            processo, self._processo = self._processo, None
        if processo is not None:
            processo.descartar()
