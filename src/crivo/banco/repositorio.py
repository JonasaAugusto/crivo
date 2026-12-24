"""Gravação de versões, execuções e conversas.

Nenhuma função faz commit: a transação é de quem chama.
"""

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crivo.banco.modelos import (
    CenarioVersao,
    Conversa,
    EstadoExecucao,
    Execucao,
    ExecucaoLado,
    Lado,
    ModoExecucao,
    Turno,
    Veredito,
)
from crivo.cenarios import Cenario, hash_cenario
from crivo.contratos import ChamadaFerramenta, ResultadoConversa, SinalSimulador
from crivo.contratos import Veredito as VereditoAvaliador
from crivo.json_seguro import marcar_nao_finitos

if TYPE_CHECKING:
    from crivo.banco.fila import TarefaRetirada

# O PostgreSQL não guarda o caractere nulo nem metades soltas de pares UTF-16.
_NAO_GRAVAVEL = re.compile("[\x00\ud800-\udfff]")

# Estados de origem aceitos para cada destino. `concluida` e `falhou` são definitivos.
# `rodando` aceita a si mesmo: é como fica a execução cujo processo morreu.
_ORIGENS: dict[EstadoExecucao, frozenset[EstadoExecucao]] = {
    "rodando": frozenset({"rodando", "interrompida", "pausada_por_teto"}),
    "interrompida": frozenset({"rodando"}),
    "pausada_por_teto": frozenset({"rodando"}),
    "concluida": frozenset({"rodando"}),
    "falhou": frozenset({"rodando"}),
}


@dataclass(frozen=True)
class DadosLado:
    agente: str
    modelo: str | None = None
    max_entrada: int | None = None
    max_saida: int | None = None
    config: dict[str, Any] | None = None  # agente remoto; None = função Python


def _gravavel(valor: Any) -> Any:
    """Troca os caracteres não graváveis por U+FFFD, para não perder a conversa por causa deles."""
    if isinstance(valor, str):
        return _NAO_GRAVAVEL.sub("\ufffd", valor)
    if isinstance(valor, dict):
        return {_gravavel(chave): _gravavel(item) for chave, item in valor.items()}
    if isinstance(valor, list | tuple):
        return [_gravavel(item) for item in valor]
    return valor


def _json_gravavel(valor: Any) -> Any:
    """Valor pronto para uma coluna JSONB. None continua None, que vira NULL."""
    return _gravavel(marcar_nao_finitos(valor))


def _lista_gravavel(
    itens: tuple[ChamadaFerramenta, ...] | tuple[SinalSimulador, ...] | None,
) -> list[dict[str, Any]] | None:
    """None continua None: no banco, NULL é desconhecido e [] é nenhum."""
    return None if itens is None else [_json_gravavel(vars(item)) for item in itens]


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


def criar_execucao(
    sessao: Session,
    *,
    lados: Mapping[Lado, DadosLado],
    rotulo: str | None,
    semente: int,
    repeticoes: int = 1,
    tempo_turno_s: int = 60,
    teto: Decimal | None = None,
    moeda: str = "USD",
    precos: dict[str, Any] | None = None,
    modo: ModoExecucao = "simulado",
    simulador: dict[str, Any] | None = None,
    regra: dict[str, Any] | None = None,
) -> Execucao:
    """`regra` é a da comparação e não muda depois. None = a execução não tem regra."""
    if "A" not in lados:
        raise ValueError("A execução precisa do lado A.")
    execucao = Execucao(
        rotulo=rotulo,
        semente=semente,
        repeticoes=repeticoes,
        tempo_turno_s=tempo_turno_s,
        teto=teto,
        moeda=moeda,
        precos=precos,
        modo=modo,
        simulador=simulador,
        regra=regra,
        lados=[ExecucaoLado(lado=lado, **vars(dados)) for lado, dados in sorted(lados.items())],
    )
    sessao.add(execucao)
    sessao.flush()
    return execucao


def gravar_conversa(
    sessao: Session,
    *,
    tarefa: "TarefaRetirada",
    resultado: ResultadoConversa,
    vereditos: list[VereditoAvaliador],
) -> Conversa:
    """Grava conversa, turnos e vereditos juntos; se um falhar, nenhum fica.

    Não confere a posse da tarefa: use `concluir_tarefa`, da fila.
    """
    conversa = Conversa(
        execucao_id=tarefa.execucao_id,
        cenario_versao_id=tarefa.cenario_versao_id,
        tarefa_id=tarefa.id,
        tentativa=tarefa.tentativa,
        ordem=tarefa.ordem,
        semente=resultado.semente,
        encerramento=resultado.encerramento,
        estado_final=_json_gravavel(resultado.estado_final),
        erro=_gravavel(resultado.erro),
        simulador_invalido=_lista_gravavel(resultado.simulador_invalido),
        turnos=[
            Turno(
                ordem=i,
                papel=turno.papel,
                texto=_gravavel(turno.texto),
                chamadas=_lista_gravavel(turno.chamadas),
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


def mudar_estado(
    sessao: Session, execucao_id: uuid.UUID, estado: EstadoExecucao, motivo: str | None = None
) -> None:
    """Muda o estado e substitui o motivo. Lança ValueError se a mudança não é permitida."""
    execucao = sessao.get(Execucao, execucao_id, with_for_update=True, populate_existing=True)
    if execucao is None:
        raise ValueError(f"A execução {execucao_id} não existe.")
    if execucao.estado not in _ORIGENS[estado]:
        raise ValueError(
            f"A execução {execucao_id} está {execucao.estado} e não pode passar para {estado}."
        )
    execucao.estado = estado
    execucao.motivo = _gravavel(motivo)
    if estado in ("concluida", "falhou"):
        # now() devolveria o início da transação, não o momento do término.
        execucao.terminada_em = func.clock_timestamp()
    sessao.flush()
