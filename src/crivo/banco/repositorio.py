"""Gravação de versões, execuções e conversas.

Nenhuma função faz commit: a transação é de quem chama.
"""

import re
import uuid
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crivo.banco.modelos import CenarioVersao, Conversa, Execucao, Turno, Veredito
from crivo.cenarios import Cenario, hash_cenario
from crivo.contratos import ResultadoConversa
from crivo.contratos import Veredito as VereditoAvaliador
from crivo.json_seguro import marcar_nao_finitos

# O PostgreSQL não guarda o caractere nulo nem metades soltas de pares UTF-16.
_NAO_GRAVAVEL = re.compile("[\x00\ud800-\udfff]")


def _gravavel(valor: Any) -> Any:
    """Troca os caracteres não graváveis por U+FFFD, para não perder a conversa por causa deles."""
    if isinstance(valor, str):
        return _NAO_GRAVAVEL.sub("\ufffd", valor)
    if isinstance(valor, dict):
        return {_gravavel(chave): _gravavel(item) for chave, item in valor.items()}
    if isinstance(valor, list | tuple):
        return [_gravavel(item) for item in valor]
    return valor


def registrar_versao(sessao: Session, cenario: Cenario) -> CenarioVersao:
    """Devolve a versão com este conteúdo ou cria a próxima.

    A trava vale até o fim da transação. Ao registrar vários cenários na mesma transação, use
    sempre a mesma ordem (a de `carregar_conjunto`) para duas execuções não se bloquearem.
    """
    sessao.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(cenario.id, 0))))
    hash_ = hash_cenario(cenario)
    existente = sessao.scalar(
        select(CenarioVersao).where(
            CenarioVersao.cenario_id == cenario.id, CenarioVersao.hash == hash_
        )
    )
    if existente is not None:
        return existente
    ultimo = sessao.scalar(
        select(func.max(CenarioVersao.numero)).where(CenarioVersao.cenario_id == cenario.id)
    )
    versao = CenarioVersao(
        cenario_id=cenario.id,
        numero=(ultimo or 0) + 1,
        hash=hash_,
        conteudo=cenario.model_dump(mode="json"),
    )
    sessao.add(versao)
    sessao.flush()
    return versao


def criar_execucao(sessao: Session, *, agente: str, rotulo: str | None, semente: int) -> Execucao:
    execucao = Execucao(agente=agente, rotulo=rotulo, semente=semente)
    sessao.add(execucao)
    sessao.flush()
    return execucao


def gravar_conversa(
    sessao: Session,
    *,
    execucao_id: uuid.UUID,
    cenario_versao_id: int,
    ordem: int,
    resultado: ResultadoConversa,
    vereditos: list[VereditoAvaliador],
) -> Conversa:
    """Grava conversa, turnos e vereditos juntos; se um falhar, nenhum fica."""
    conversa = Conversa(
        execucao_id=execucao_id,
        cenario_versao_id=cenario_versao_id,
        ordem=ordem,
        semente=resultado.semente,
        encerramento=resultado.encerramento,
        estado_final=_gravavel(marcar_nao_finitos(resultado.estado_final)),
        erro=_gravavel(resultado.erro),
        turnos=[
            Turno(
                ordem=i,
                papel=turno.papel,
                texto=_gravavel(turno.texto),
                chamadas=[
                    {
                        "nome": _gravavel(c.nome),
                        "argumentos": _gravavel(marcar_nao_finitos(c.argumentos)),
                    }
                    for c in turno.chamadas
                ],
            )
            for i, turno in enumerate(resultado.turnos)
        ],
        vereditos=[
            Veredito(
                criterio_id=veredito.criterio_id,
                tipo=veredito.tipo,
                avaliador_versao=veredito.avaliador_versao,
                resultado=veredito.resultado,
                evidencia=_gravavel(veredito.evidencia),
            )
            for veredito in vereditos
        ],
    )
    # O savepoint desfaz só esta conversa, mesmo que quem chama trate o erro e continue.
    with sessao.begin_nested():
        sessao.add(conversa)
    return conversa


def finalizar_execucao(
    sessao: Session, execucao_id: uuid.UUID, estado: Literal["concluida", "falhou"]
) -> None:
    execucao = sessao.get(Execucao, execucao_id, with_for_update=True, populate_existing=True)
    if execucao is None or execucao.estado != "rodando":
        raise ValueError(f"A execução {execucao_id} não existe ou não está rodando.")
    execucao.estado = estado
    # now() devolveria o início da transação, não o momento do término.
    execucao.terminada_em = func.clock_timestamp()
    sessao.flush()
