"""Laço de conversa entre cliente simulado e agente, sem banco e sem rede."""

import hashlib
import time
from collections.abc import Callable
from functools import partial
from itertools import count
from typing import TYPE_CHECKING, Any

from crivo.adaptadores import descrever_erro
from crivo.cenarios import Cenario
from crivo.contratos import (
    AgenteTestado,
    ComUso,
    Encerramento,
    FalaCliente,
    FalaInvalida,
    Medidor,
    PararConversa,
    ResultadoConversa,
    SessaoAgente,
    SimuladorIndisponivel,
    SimuladorInstavel,
    Turno,
    UsuarioSimulado,
)
from crivo.usuario_llm import ConversaNaoCabe
from crivo.verificador_simulador import verificar

if TYPE_CHECKING:
    from crivo.banco.modelos import PapelChamada

TENTATIVAS = 3  # por fala do cliente simulado
ESPERAS = (1, 4)  # segundos, após cada falha passageira do provedor dele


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
    medidor: Medidor | None = None,
    esperar: Callable[[float], object] = time.sleep,
    verificar_cliente: bool = False,
) -> ResultadoConversa:
    """Conversa até o cliente encerrar, o agente falhar ou acabar o limite de respostas.

    `semente` é a já derivada, a mesma entregue ao cliente simulado. Erros do agente viram
    `erro_agente`; uma fala que continua inválida depois das tentativas vira `erro_simulador`.
    Outros erros do cliente simulado são do Crivo e se propagam, assim como PararConversa, que
    avisa que a conversa não pode continuar. Nos dois casos a sessão do agente não é encerrada.

    `esperar` pode voltar antes da hora: quem interrompe a execução é o medidor.
    `verificar_cliente` marca se o cliente saiu do papel, menos em `erro_simulador`.
    """

    def medir[T: ComUso](papel: "PapelChamada", turno: int, chamada: Callable[[], T]) -> T:
        return chamada() if medidor is None else medidor.medir(papel, turno, chamada)

    def ouvir_cliente(turno: int, historico: tuple[Turno, ...]) -> FalaCliente:
        esperas = iter(ESPERAS)
        for tentativa in count(1):
            try:
                # Cada tentativa é medida à parte, com reserva e registro próprios.
                return medir("simulador", turno, partial(usuario.falar, historico))
            except ConversaNaoCabe:
                raise
            except FalaInvalida:
                if tentativa == TENTATIVAS:
                    raise
            except SimuladorInstavel as falha:
                if tentativa == TENTATIVAS:
                    raise SimuladorIndisponivel(str(falha)) from falha
                esperar(next(esperas))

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
        for turno in range(1, cenario.limite_turnos + 1):
            historico = tuple(turnos)
            try:
                fala = ouvir_cliente(turno, historico)
            except FalaInvalida as falha:
                encerramento, erro = "erro_simulador", str(falha)
                break
            turnos.append(Turno("cliente", fala.texto))
            if fala.estado != "continua":
                encerramento = fala.estado
                break
            try:
                # O histórico não inclui a mensagem atual, que vai à parte.
                resposta = medir("agente", turno, partial(sessao.responder, fala.texto, historico))
            except PararConversa:
                raise
            except Exception as falha:
                encerramento, erro = "erro_agente", descrever_erro(falha)
                break
            turnos.append(Turno("agente", resposta.texto, resposta.chamadas))

        try:
            estado_final = sessao.encerrar()
        except PararConversa:
            raise
        except Exception as falha:
            # O primeiro erro é o que explica a conversa.
            if encerramento != "erro_simulador":
                encerramento, erro = "erro_agente", erro or descrever_erro(falha)

    return ResultadoConversa(
        cenario_id=cenario.id,
        semente=semente,
        turnos=tuple(turnos),
        encerramento=encerramento,
        estado_final=estado_final,
        erro=erro,
        simulador_invalido=(
            verificar(cenario, tuple(turnos), encerramento)
            if verificar_cliente and encerramento != "erro_simulador"
            else None
        ),
    )
