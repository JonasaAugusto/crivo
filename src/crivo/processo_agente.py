"""Lado do agente: atende pedidos do Crivo, um por linha JSON, em um processo próprio.

Isolamento de falhas, não de segurança: o agente continua com as permissões do usuário. Ele pode
travar ou cair sem levar o Crivo junto, mas ainda lê arquivos e usa a rede como quem o iniciou.

Pedidos: `carregar`, `abrir`, `responder` e `encerrar`. Cada um recebe uma linha:
`{"ok": ...}` ou `{"erro": {"tipo": "configuracao" | "agente", "mensagem": ...}}`.
"""

import json
import os
import signal
import sys
import threading
import time
from typing import Any

from crivo.adaptadores import (
    AgenteFuncao,
    ErroConfiguracaoAgente,
    carregar_agente,
    descrever_erro,
)
from crivo.contratos import ChamadaFerramenta, RespostaAgente, SessaoAgente, Turno

LIMITE_LINHA = 8 * 1024 * 1024
INTERVALO_VIGIA = 0.5


def codificar(corpo: dict[str, Any]) -> bytes:
    # surrogatepass: um texto com caractere partido chega igual ao outro lado.
    texto = json.dumps(corpo, ensure_ascii=False, allow_nan=False)
    return texto.encode("utf-8", "surrogatepass") + b"\n"


def _separar_protocolo() -> tuple[int, int]:
    """Reserva os canais do protocolo: `print` vai para a saída de erro e `input` recebe o fim."""
    entrada, saida = os.dup(0), os.dup(1)
    nulo = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nulo, 0)
    os.close(nulo)
    os.dup2(2, 1)
    # Como na CLI: a página de código local do Windows perderia os acentos.
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout = sys.stderr
    return entrada, saida


def _guardar_grupo(agente: int) -> None:
    """Roda em um processo auxiliar: quando o agente some, encerra o que ele criou."""
    try:
        os.closerange(0, 256)
        while os.getppid() == agente:
            time.sleep(INTERVALO_VIGIA)
        os.killpg(agente, signal.SIGKILL)
    finally:
        os._exit(0)


def _vigiar_pai(pai: int) -> None:
    while os.getppid() == pai:
        time.sleep(INTERVALO_VIGIA)
    os.killpg(os.getpgrp(), signal.SIGKILL)


def _proteger_posix(pai: int, canais: tuple[int, int]) -> None:
    """Faz agente e filhos terminarem quando o Crivo morre. No Windows, o Job Object cuida disso.

    A thread cobre o caso comum. Com o GIL preso ela não roda: no Linux, o sinal do sistema mata
    só o agente, e o processo auxiliar encerra o restante do grupo.
    """
    # Um fork do agente não pode manter os canais abertos depois que o agente morrer.
    os.register_at_fork(after_in_child=lambda: [os.close(canal) for canal in canais])
    agente = os.getpid()
    if os.fork() == 0:
        _guardar_grupo(agente)
    if sys.platform == "linux":
        import ctypes

        ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    threading.Thread(target=_vigiar_pai, args=(pai,), daemon=True).start()


def _ler_turno(dados: dict[str, Any]) -> Turno:
    chamadas = tuple(ChamadaFerramenta(c["nome"], c["argumentos"]) for c in dados["chamadas"])
    return Turno(dados["papel"], dados["texto"], chamadas)


def _montar_resposta(resposta: RespostaAgente) -> dict[str, Any]:
    uso = resposta.uso
    return {
        "texto": resposta.texto,
        "chamadas": [{"nome": c.nome, "argumentos": c.argumentos} for c in resposta.chamadas],
        "uso": uso
        and {
            "modelo": uso.modelo,
            "tokens_entrada": uso.tokens_entrada,
            "tokens_saida": uso.tokens_saida,
        },
    }


class _Atendente:
    def __init__(self) -> None:
        self._agente: AgenteFuncao | None = None
        self._sessoes: dict[int, SessaoAgente] = {}

    def atender(self, pedido: dict[str, Any]) -> Any:
        match pedido["pedido"]:
            case "carregar":
                pasta = os.getcwd()
                if pasta not in sys.path:
                    sys.path.insert(0, pasta)
                self._agente = carregar_agente(pedido["referencia"])
                return None
            case "abrir":
                sessao = self._agente.abrir(pedido["conversa_id"], pedido["semente"])
                self._sessoes[pedido["sessao"]] = sessao
                return None
            case "responder":
                historico = tuple(_ler_turno(t) for t in pedido["historico"])
                sessao = self._sessoes[pedido["sessao"]]
                return _montar_resposta(sessao.responder(pedido["mensagem"], historico))
            case "encerrar":
                return self._sessoes.pop(pedido["sessao"]).encerrar()
            case outro:
                raise ValueError(f"pedido desconhecido: {outro!r}")


def _responder_pedido(atendente: _Atendente, pedido: dict[str, Any]) -> bytes:
    try:
        linha = codificar({"ok": atendente.atender(pedido)})
        if len(linha) > LIMITE_LINHA:
            raise ValueError(f"a resposta passa do limite de {LIMITE_LINHA // 1024**2} MiB")
        return linha
    except BaseException as erro:
        if pedido["pedido"] != "carregar":
            tipo, mensagem = "agente", descrever_erro(erro)
        elif isinstance(erro, ErroConfiguracaoAgente):
            tipo, mensagem = "configuracao", str(erro)
        else:
            tipo, mensagem = "configuracao", f"Falha ao importar o agente: {descrever_erro(erro)}"
        return codificar({"erro": {"tipo": tipo, "mensagem": mensagem}})


def principal() -> None:
    canais = _separar_protocolo()
    # Só servia para a partida; um Python iniciado pelo agente não deve herdá-la.
    os.environ.pop("__PYVENV_LAUNCHER__", None)
    entrada = os.fdopen(canais[0], "rb", closefd=False)
    saida = os.fdopen(canais[1], "wb", closefd=False)
    # Nada do agente é importado antes da primeira linha, que só chega com a árvore protegida.
    primeira = entrada.readline()
    if not primeira:
        return
    pedido = json.loads(primeira)
    if sys.platform != "win32":
        _proteger_posix(pedido["pai"], canais)
    atendente = _Atendente()
    while True:
        saida.write(_responder_pedido(atendente, pedido))
        saida.flush()
        linha = entrada.readline()
        if not linha:
            return
        pedido = json.loads(linha)


if __name__ == "__main__":
    principal()
