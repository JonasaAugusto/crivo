"""O que o juiz por LLM respondeu sobre cada conversa: gravar, ver o que falta e ler o histórico.

O juiz é tão cego quanto a pessoa: recebe `ItemJuiz`, e as consultas de `pendentes` não leem de
que versão do agente é a conversa, nem veredito, rótulo ou leitura. Julgar de novo com outra versão
do juiz acrescenta; nada antigo é trocado. Nenhuma função daqui faz commit.
"""

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from crivo.banco.modelos import (
    CenarioVersao,
    Conversa,
    Execucao,
    Julgamento,
    LeituraSimulador,
    RodadaRotulo,
    RotuloHumano,
    Turno,
)
from crivo.cenarios import Cenario
from crivo.contratos import Papel, Resultado
from crivo.juiz import SEMENTE, CriterioJuiz, ItemJuiz, Parecer

if TYPE_CHECKING:  # carregaria os adaptadores, que o painel não pode ter
    from crivo.config_remota import ConfigJuiz


class ErroJulgamento(Exception):
    """A execução não pode ser julgada."""


@dataclass(frozen=True)
class Pendente:
    conversa: uuid.UUID
    criterio: CriterioJuiz
    item: ItemJuiz


@dataclass(frozen=True)
class Pendentes:
    itens: tuple[Pendente, ...]
    # Conversas que ficam fora, seja qual for o critério.
    erro_simulador: int
    sem_atendente: int  # nenhuma fala dele, com ou sem erro: não há o que julgar


@dataclass(frozen=True)
class JulgamentoLido:
    """Ou há resultado, com trecho e turno, ou há motivo de recusa."""

    criterio: str
    pergunta: str
    versao_juiz: str
    modelo: str
    digest_modelo: str
    configuracao: Mapping[str, Any]
    resultado: Resultado | None
    trecho: str | None
    turno: int | None
    motivo_recusa: str | None
    tentativas: int
    tokens_entrada: int | None
    tokens_saida: int | None
    latencia_ms: int
    criado_em: datetime


def pendentes(
    sessao: Session,
    execucao_id: uuid.UUID,
    criterios: Sequence[CriterioJuiz],
    versoes: Mapping[str, str],
) -> Pendentes:
    """O que falta julgar. `versoes` diz, pelo id do critério, a versão do juiz a procurar.

    Resposta recusada também conta como feita: com a mesma semente, repetir não acrescenta nada.
    """
    _exigir_completa(sessao, execucao_id)
    conversas = sessao.execute(
        select(Conversa.id, Conversa.encerramento, CenarioVersao.conteudo)
        .join(CenarioVersao, CenarioVersao.id == Conversa.cenario_versao_id)
        .where(Conversa.execucao_id == execucao_id)
        .order_by(Conversa.ordem)
    ).all()
    falas: dict[uuid.UUID, list[tuple[Papel, str]]] = {}
    for conversa, papel, texto in sessao.execute(
        select(Turno.conversa_id, Turno.papel, Turno.texto)
        .join(Conversa, Conversa.id == Turno.conversa_id)
        .where(Conversa.execucao_id == execucao_id)
        .order_by(Turno.conversa_id, Turno.ordem)
    ):
        falas.setdefault(conversa, []).append((papel, texto))
    procuradas = [(criterio.id, versoes[criterio.id]) for criterio in criterios]
    feitos = {
        tuple(linha)
        for linha in sessao.execute(
            select(Julgamento.conversa_id, Julgamento.criterio)
            .join(Conversa, Conversa.id == Julgamento.conversa_id)
            .where(
                Conversa.execucao_id == execucao_id,
                tuple_(Julgamento.criterio, Julgamento.versao_juiz).in_(procuradas),
            )
        )
    }

    itens: list[Pendente] = []
    erro_simulador = sem_atendente = 0
    for conversa in conversas:
        da_conversa = tuple(falas.get(conversa.id, ()))
        if conversa.encerramento == "erro_simulador":
            erro_simulador += 1
            continue
        if not any(papel == "agente" for papel, _ in da_conversa):
            sem_atendente += 1
            continue
        faltam = [c for c in criterios if (conversa.id, c.id) not in feitos]
        if faltam:
            cenario = Cenario.model_validate(conversa.conteudo)
            item = ItemJuiz(cenario.persona.descricao, cenario.objetivo, da_conversa)
            itens += [Pendente(conversa.id, criterio, item) for criterio in faltam]
    return Pendentes(tuple(itens), erro_simulador, sem_atendente)


def gravar(
    sessao: Session,
    conversa_id: uuid.UUID,
    criterio: CriterioJuiz,
    parecer: Parecer,
    *,
    versao: str,
    config: "ConfigJuiz",
    digest: str,
    semente: int = SEMENTE,
) -> bool:
    """Falso se esta versão já tinha julgado: vale a resposta que chegou primeiro."""
    execucao_id = sessao.scalar(select(Conversa.execucao_id).where(Conversa.id == conversa_id))
    if execucao_id is None:
        raise ErroJulgamento(f"A conversa {conversa_id} não existe.")
    _exigir_completa(sessao, execucao_id)
    uso = parecer.uso
    # Se a mesma versão estiver sendo gravada em outra transação, o banco espera por ela.
    gravado = sessao.scalar(
        insert(Julgamento)
        .values(
            conversa_id=conversa_id,
            criterio=criterio.id,
            pergunta=criterio.pergunta,
            versao_juiz=versao,
            modelo=config.parametros.modelo,
            digest_modelo=digest,
            configuracao=asdict(config) | {"semente": semente},
            resultado=parecer.resultado,
            trecho=parecer.trecho,
            turno=parecer.turno,
            motivo_recusa=parecer.motivo_recusa,
            tentativas=parecer.tentativas,
            tokens_entrada=uso.tokens_entrada if uso else None,
            tokens_saida=uso.tokens_saida if uso else None,
            latencia_ms=parecer.latencia_ms,
        )
        .on_conflict_do_nothing(
            index_elements=[
                Julgamento.conversa_id,
                Julgamento.criterio,
                Julgamento.versao_juiz,
            ]
        )
        .returning(Julgamento.id)
    )
    return gravado is not None


def historico(sessao: Session, conversa_id: uuid.UUID) -> list[JulgamentoLido]:
    """Todos os julgamentos da conversa, de qualquer versão, do mais novo para o mais antigo."""
    colunas = [getattr(Julgamento, nome) for nome in JulgamentoLido.__dataclass_fields__]
    return [
        JulgamentoLido(**linha._mapping)
        for linha in sessao.execute(
            select(*colunas)
            .where(Julgamento.conversa_id == conversa_id)
            .order_by(Julgamento.criado_em.desc(), Julgamento.id.desc())
        )
    ]


def resultado_do_juiz_escondido(sessao: Session, execucoes: Iterable[uuid.UUID]) -> str | None:
    """Por que ninguém pode ver ainda o que o juiz respondeu, ou None se pode.

    Vale para a execução inteira, e não só para as conversas da rodada: a taxa do juiz também
    influenciaria quem está rotulando.
    """
    ids = list(execucoes)
    aberta = (
        select(RotuloHumano.rodada_id)
        .join(RodadaRotulo, RodadaRotulo.id == RotuloHumano.rodada_id)
        .where(RodadaRotulo.execucao_id.in_(ids), RotuloHumano.resultado.is_(None))
    )
    if sessao.scalar(select(aberta.exists())):
        return (
            "Há uma rodada de rótulos aberta nesta execução. O resultado do juiz só aparece quando "
            "ela terminar, para não influenciar quem responde."
        )
    # Aqui não há rodada aberta: a que existir está terminada, e quem rotulou leu as conversas.
    lida = (
        select(LeituraSimulador.id)
        .join(Conversa, Conversa.id == LeituraSimulador.conversa_id)
        .where(Conversa.execucao_id == Execucao.id)
    )
    rotulada = select(RodadaRotulo.id).where(RodadaRotulo.execucao_id == Execucao.id)
    por_ler = select(Execucao.id).where(
        Execucao.id.in_(ids), Execucao.modo == "llm", ~lida.exists(), ~rotulada.exists()
    )
    if sessao.scalar(select(por_ler.exists())):
        return (
            "Nenhuma pessoa leu ainda as conversas desta execução. O resultado do juiz só aparece "
            "depois da leitura ou de uma rodada de rótulos, para não influenciar quem vai ler."
        )
    return None


def _exigir_completa(sessao: Session, execucao_id: uuid.UUID) -> None:
    estado = sessao.scalar(select(Execucao.estado).where(Execucao.id == execucao_id))
    if estado is None:
        raise ErroJulgamento(f"A execução {execucao_id} não existe.")
    if estado != "concluida":
        raise ErroJulgamento(f"A execução {execucao_id} não está completa.")
