"""Laço de conversa entre cliente simulado e agente, sem banco e sem rede."""

import hashlib
from typing import Any

from crivo.adaptadores import descrever_erro
from crivo.cenarios import Cenario
from crivo.contratos import (
    AgenteTestado,
    Encerramento,
    ResultadoConversa,
    SessaoAgente,
    Turno,
    UsuarioSimulado,
)


def derivar_semente(semente: int, cenario_id: str) -> int:
    """Semente própria do cenário, estável entre processos e com 63 bits (cabe em BIGINT)."""
    resumo = hashlib.sha256(f"{semente}:{cenario_id}".encode()).digest()
    return int.from_bytes(resumo[:8], "big") >> 1


def conversar(
    cenario: Cenario,
    agente: AgenteTestado,
    usuario: UsuarioSimulado,
    *,
    conversa_id: str,
    semente: int,
) -> ResultadoConversa:
    """Conversa até o cliente encerrar, o agente falhar ou acabar o limite de respostas.

    `semente` é a já derivada, a mesma entregue ao cliente simulado. Erros do agente viram
    `erro_agente`; erros do cliente simulado são do Crivo e se propagam.
    """
    turnos: list[Turno] = []
    encerramento: Encerramento = "limite_turnos"
    estado_final: dict[str, Any] = {}
    erro: str | None = None
    sessao: SessaoAgente | None = None

    try:
        sessao = agente.abrir(conversa_id, semente)
    except Exception as falha:
        encerramento, erro = "erro_agente", descrever_erro(falha)

    if sessao is not None:
        for _ in range(cenario.limite_turnos):
            historico = tuple(turnos)
            fala = usuario.falar(historico)
            turnos.append(Turno("cliente", fala.texto))
            if fala.estado != "continua":
                encerramento = fala.estado
                break
            try:
                # O histórico não inclui a mensagem atual, que vai à parte.
                resposta = sessao.responder(fala.texto, historico)
            except Exception as falha:
                encerramento, erro = "erro_agente", descrever_erro(falha)
                break
            turnos.append(Turno("agente", resposta.texto, resposta.chamadas))

        try:
            estado_final = sessao.encerrar()
        except Exception as falha:
            # O primeiro erro é o que explica a conversa.
            encerramento, erro = "erro_agente", erro or descrever_erro(falha)

    return ResultadoConversa(
        cenario_id=cenario.id,
        semente=semente,
        turnos=tuple(turnos),
        encerramento=encerramento,
        estado_final=estado_final,
        erro=erro,
    )
