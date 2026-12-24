"""Leitura do que a comparação precisa, em um só instante e sem escrever nada.

Um veredito entre execuções que não se comparam seria um número certo para a pergunta errada. Por
isso a leitura recusa e diz tudo o que é diferente.
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import Row, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from crivo.banco.modelos import (
    CenarioVersao,
    Chamada,
    Conversa,
    Execucao,
    ExecucaoLado,
    Lado,
    Tarefa,
    Veredito,
)
from crivo.clientes_medidos import aprovado
from crivo.comparacao import ConversaAvaliada, CriterioAvaliado, Entrada, Situacao
from crivo.regra import ErroRegra, RegraComparacao, de_json

DIFERENCAS_MOSTRADAS = 20


class ErroComparacao(Exception):
    """A execução não existe, não tem o que comparar ou foi pedida de um jeito que não vale."""


class ErroIncompativel(ErroComparacao):
    def __init__(self, diferencas: Sequence[str]) -> None:
        mostradas = tuple(diferencas[:DIFERENCAS_MOSTRADAS])
        if sobra := len(diferencas) - len(mostradas):
            mostradas += (f"diferenças que não couberam aqui: {sobra}",)
        self.diferencas = mostradas
        super().__init__("Os dois lados não se comparam:\n- " + "\n- ".join(mostradas))


@dataclass(frozen=True)
class Origem:
    base: uuid.UUID
    nova: uuid.UUID  # igual à base quando A e B estão na mesma execução
    agentes: dict[Lado, str]
    repeticoes: int
    estado: dict[Lado, str]
    intercaladas: bool  # False em duas execuções: cada uma rodou em um momento


@dataclass(frozen=True)
class _Lida:
    """Uma execução, sem as conversas."""

    dados: Row
    agentes: dict[str, str]  # por lado
    versoes: dict[int, Row]  # os cenários da fila, por id da versão
    total: int
    regra: RegraComparacao | None


def carregar(
    sessao: Session, base: uuid.UUID, nova: uuid.UUID | None = None
) -> tuple[Origem, Entrada]:
    """Lê os lados A e B de uma execução. Lança ErroComparacao ou ErroIncompativel.

    Exige uma sessão sem transação aberta: abre e encerra a sua, para todas as consultas verem o
    mesmo instante. Uma execução parada no meio é lida, com menos conversas que o previsto.
    """
    with sessao.begin():
        sessao.connection(
            execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}
        )
        lida = _ler_execucao(sessao, base)
        if "B" not in lida.agentes:
            raise ErroComparacao(
                f"A execução {base} só tem o lado A. Informe também a segunda execução."
            )
        vereditos = _ler_vereditos(sessao, [base])
        if diferencas := _comparar_avaliadores(vereditos):
            raise ErroIncompativel(diferencas)
        origem = Origem(
            base=base,
            nova=base,
            agentes=dict(lida.agentes),
            repeticoes=lida.dados.repeticoes,
            estado=dict.fromkeys(lida.agentes, lida.dados.estado),
            intercaladas=True,
        )
        return origem, _montar(lida, lida.total, _ler_conversas(sessao, lida, vereditos))


def _ler_execucao(sessao: Session, execucao_id: uuid.UUID) -> _Lida:
    dados = sessao.execute(
        select(
            Execucao.id,
            Execucao.modo,
            Execucao.estado,
            Execucao.repeticoes,
            Execucao.moeda,
            Execucao.simulador,
            Execucao.regra,
        ).where(Execucao.id == execucao_id)
    ).one_or_none()
    if dados is None:
        raise ErroComparacao(f"A execução {execucao_id} não existe.")
    agentes = sessao.execute(
        select(ExecucaoLado.lado, ExecucaoLado.agente)
        .where(ExecucaoLado.execucao_id == execucao_id)
        .order_by(ExecucaoLado.lado)
    )
    total = sessao.scalar(
        select(func.count()).select_from(Tarefa).where(Tarefa.execucao_id == execucao_id)
    )
    if not total:
        raise ErroComparacao(f"A execução {execucao_id} não tem nenhuma conversa prevista.")
    versoes = sessao.execute(
        select(
            CenarioVersao.id,
            CenarioVersao.cenario_id,
            CenarioVersao.numero,
            CenarioVersao.conteudo["criterios"].label("criterios"),
        ).where(
            CenarioVersao.id.in_(
                select(Tarefa.cenario_versao_id).where(Tarefa.execucao_id == execucao_id)
            )
        )
    )
    try:
        # A regra padrão não substitui a ilegível: seria uma margem que ninguém fixou.
        regra = None if dados.regra is None else de_json(dados.regra)
    except ErroRegra as erro:
        raise ErroComparacao(f"Execução {execucao_id}: {erro}") from None
    return _Lida(
        dados=dados,
        agentes={lado: agente for lado, agente in agentes},
        versoes={versao.id: versao for versao in versoes},
        total=total,
        regra=regra,
    )


def _ler_vereditos(sessao: Session, execucoes: Iterable[uuid.UUID]) -> Sequence[Row]:
    """O último veredito de cada critério, como no resumo."""
    return sessao.execute(
        select(
            Veredito.conversa_id,
            CenarioVersao.cenario_id,
            Veredito.criterio_id,
            Veredito.tipo,
            Veredito.avaliador_versao,
            Veredito.resultado,
            Veredito.evidencia,
        )
        .join(Conversa, Conversa.id == Veredito.conversa_id)
        .join(CenarioVersao, CenarioVersao.id == Conversa.cenario_versao_id)
        .where(Conversa.execucao_id.in_(list(execucoes)))
        .ext(distinct_on(Veredito.conversa_id, Veredito.criterio_id))
        .order_by(Veredito.conversa_id, Veredito.criterio_id, Veredito.id.desc())
    ).all()


def _comparar_avaliadores(vereditos: Iterable[Row]) -> list[str]:
    """Cada critério de um cenário precisa ter sido avaliado por uma só versão."""
    versoes: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for v in vereditos:
        # Com o tipo na chave, um critério que mudou de tipo aparece só como cenário diferente.
        versoes[v.cenario_id, v.criterio_id, v.tipo].add(v.avaliador_versao)
    # O mesmo critério costuma estar em vários cenários: basta dizer uma vez.
    return sorted(
        {
            f"avaliador do critério `{criterio}`: "
            + " e ".join(f"`{versao}`" for versao in sorted(usadas))
            for (_, criterio, _), usadas in versoes.items()
            if len(usadas) > 1
        }
    )


def _ler_conversas(
    sessao: Session, lida: _Lida, vereditos: Iterable[Row], lado: Lado | None = None
) -> list[ConversaAvaliada]:
    """As conversas concluídas. `lado` troca o gravado, quando a execução é um lado inteiro."""
    da_conversa: dict[uuid.UUID, dict[str, Row]] = defaultdict(dict)
    for v in vereditos:
        da_conversa[v.conversa_id][v.criterio_id] = v
    concluida = Chamada.estado == "concluida"
    # Só a tentativa gravada: a interrompida não produziu esta conversa.
    linhas = sessao.execute(
        select(
            Conversa.id,
            Conversa.cenario_versao_id,
            Conversa.encerramento,
            Conversa.simulador_invalido,
            Tarefa.lado,
            Tarefa.repeticao,
            func.count(Chamada.id).label("chamadas"),
            func.count(Chamada.custo).label("com_custo"),
            func.sum(Chamada.custo).label("custo"),
            func.count(Chamada.id).filter(concluida).label("concluidas"),
            func.count(Chamada.latencia_ms).filter(concluida).label("com_latencia"),
            func.avg(Chamada.latencia_ms).filter(concluida).label("latencia"),
        )
        .join(Tarefa, Tarefa.id == Conversa.tarefa_id)
        .outerjoin(
            Chamada,
            (Chamada.tarefa_id == Tarefa.id)
            & (Chamada.tentativa == Conversa.tentativa)
            & (Chamada.papel == "agente"),
        )
        .where(Conversa.execucao_id == lida.dados.id, Tarefa.estado == "concluida")
        .group_by(Conversa.id, Tarefa.id)
        .order_by(Tarefa.ordem)
    )
    return [
        ConversaAvaliada(
            id=str(linha.id),
            cenario=lida.versoes[linha.cenario_versao_id].cenario_id,
            lado=lado or linha.lado,
            repeticao=linha.repeticao,
            situacao=_situacao(linha),
            criterios=_criterios(
                lida.versoes[linha.cenario_versao_id].criterios, da_conversa[linha.id]
            ),
            custo=_custo(linha),
            latencia_ms=_latencia(linha),
        )
        for linha in linhas
    ]


def _situacao(linha: Row) -> Situacao:
    if linha.encerramento == "erro_simulador":
        return "erro_simulador"
    # Nulo é o cliente por roteiro, que não é verificado; lista vazia é o verificado e válido.
    return "simulador_invalido" if linha.simulador_invalido else "valida"


def _criterios(
    do_cenario: Iterable[Mapping[str, Any]], vereditos: Mapping[str, Row]
) -> tuple[CriterioAvaliado, ...]:
    avaliados = []
    for criterio in do_cenario:
        veredito = vereditos.get(criterio["id"])
        avaliados.append(
            CriterioAvaliado(
                id=criterio["id"],
                resultado="nao_avaliavel" if veredito is None else veredito.resultado,
                # Versões gravadas antes da fase 4 não têm o campo.
                critico=criterio.get("critico", False),
                evidencia="sem veredito gravado" if veredito is None else veredito.evidencia,
            )
        )
    return tuple(avaliados)


def _custo(linha: Row) -> Decimal | None:
    """Faltou o custo de uma chamada, falta o da conversa: a soma do resto seria menor."""
    return linha.custo if 0 < linha.chamadas == linha.com_custo else None


def _latencia(linha: Row) -> float | None:
    """Média das respostas do agente na conversa. Como no resumo, chamada que falhou não conta."""
    return float(linha.latencia) if 0 < linha.concluidas == linha.com_latencia else None


def _montar(lida: _Lida, total: int, conversas: Iterable[ConversaAvaliada]) -> Entrada:
    simulado = lida.dados.modo == "simulado"
    return Entrada(
        regra=lida.regra,
        simulado=simulado,
        moeda=lida.dados.moeda,
        cliente_aprovado=simulado or aprovado(lida.dados.simulador),
        total=total,
        conversas=tuple(conversas),
    )
