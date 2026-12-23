"""Executa os cenários em sequência, avalia e grava cada conversa."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crivo.avaliadores import avaliar
from crivo.banco.repositorio import (
    criar_execucao,
    finalizar_execucao,
    gravar_conversa,
    registrar_versao,
)
from crivo.cenarios import Cenario
from crivo.contratos import AgenteTestado, ResultadoConversa, Veredito
from crivo.conversa import conversar, derivar_semente
from crivo.usuario_simulado import UsuarioRoteirizado

# A coluna é BIGINT com sinal.
SEMENTE_MINIMA, SEMENTE_MAXIMA = -(2**63), 2**63 - 1


class ErroExecucao(Exception):
    pass


@dataclass(frozen=True)
class ConversaConcluida:
    versao: int
    resultado: ResultadoConversa
    vereditos: list[Veredito]


@dataclass(frozen=True)
class ResumoExecucao:
    execucao_id: uuid.UUID
    conversas: int
    criterios_passaram: int
    criterios_falharam: int


def _conferir(cenarios: list[Cenario], semente: int) -> None:
    if not SEMENTE_MINIMA <= semente <= SEMENTE_MAXIMA:
        raise ErroExecucao(f"A semente precisa estar entre {SEMENTE_MINIMA} e {SEMENTE_MAXIMA}.")
    if not cenarios:
        raise ErroExecucao("Nenhum cenário para rodar.")
    sem_roteiro = [c.id for c in cenarios if c.roteiro is None]
    if sem_roteiro:
        raise ErroExecucao(
            f"O modo simulado exige o campo roteiro. Falta em: {', '.join(sem_roteiro)}."
        )


def _marcar_falha(motor: Engine, execucao_id: uuid.UUID) -> bool:
    try:
        with Session(motor) as sessao, sessao.begin():
            finalizar_execucao(sessao, execucao_id, "falhou")
    except (SQLAlchemyError, ValueError):
        return False
    return True


def executar(
    motor: Engine,
    cenarios: list[Cenario],
    agente: AgenteTestado,
    *,
    referencia: str,
    rotulo: str | None,
    semente: int,
    ao_concluir: Callable[[ConversaConcluida], None] | None = None,
) -> ResumoExecucao:
    """Roda cada cenário uma vez, em ordem de id.

    Cada conversa tem sua própria transação, aberta só depois da avaliação: uma falha não desfaz
    as anteriores, e nenhuma transação fica aberta enquanto o agente responde.
    """
    _conferir(cenarios, semente)
    cenarios = sorted(cenarios, key=lambda c: c.id)
    try:
        with Session(motor) as sessao, sessao.begin():
            versoes = [(v.id, v.numero) for v in (registrar_versao(sessao, c) for c in cenarios)]
            execucao_id = criar_execucao(
                sessao, agente=referencia, rotulo=rotulo, semente=semente
            ).id
    except SQLAlchemyError as erro:
        raise ErroExecucao(
            f"Falha ao criar a execução no banco ({type(erro).__name__}). Nada foi gravado."
        ) from erro

    passaram = falharam = gravadas = 0
    try:
        for ordem, (cenario, (versao_id, numero)) in enumerate(zip(cenarios, versoes, strict=True)):
            semente_cenario = derivar_semente(semente, cenario.id)
            resultado = conversar(
                cenario,
                agente,
                UsuarioRoteirizado(cenario, semente_cenario),
                conversa_id=f"{execucao_id}:{cenario.id}",
                semente=semente_cenario,
            )
            vereditos = avaliar(cenario, resultado)
            with Session(motor) as sessao, sessao.begin():
                gravar_conversa(
                    sessao,
                    execucao_id=execucao_id,
                    cenario_versao_id=versao_id,
                    ordem=ordem,
                    resultado=resultado,
                    vereditos=vereditos,
                )
            gravadas += 1
            acertos = sum(v.resultado == "passou" for v in vereditos)
            passaram += acertos
            falharam += len(vereditos) - acertos
            if ao_concluir is not None:
                ao_concluir(ConversaConcluida(numero, resultado, vereditos))
        with Session(motor) as sessao, sessao.begin():
            finalizar_execucao(sessao, execucao_id, "concluida")
    except BaseException as erro:
        # Inclui Ctrl+C: a execução não pode ficar como se ainda estivesse rodando.
        marcada = _marcar_falha(motor, execucao_id)
        if not isinstance(erro, SQLAlchemyError):
            raise
        estado = "ficou como falhou" if marcada else "não pôde ser marcada como falhou"
        raise ErroExecucao(
            f"Falha ao gravar no banco ({type(erro).__name__}). A execução {execucao_id} {estado}; "
            f"conversas já gravadas: {gravadas} de {len(cenarios)}."
        ) from erro
    return ResumoExecucao(execucao_id, gravadas, passaram, falharam)
