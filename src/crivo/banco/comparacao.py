"""Leitura do que a comparação precisa, em um só instante e sem escrever nada.

Um veredito entre execuções que não se comparam seria um número certo para a pergunta errada. Por
isso a leitura recusa e diz tudo o que é diferente.
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import Row, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from crivo.banco.julgamento import resultado_do_juiz_escondido
from crivo.banco.modelos import (
    CenarioVersao,
    Chamada,
    Conversa,
    Execucao,
    ExecucaoLado,
    Julgamento,
    Lado,
    Tarefa,
    Turno,
    Veredito,
)
from crivo.clientes_medidos import aprovado
from crivo.comparacao import (
    ConversaAvaliada,
    ConversaJulgada,
    CriterioAvaliado,
    Entrada,
    RespostaJuiz,
    Situacao,
)
from crivo.juiz import CRITERIOS_JUIZ, versao_juiz
from crivo.regra import ErroRegra, RegraComparacao, de_json

if TYPE_CHECKING:  # carregaria os adaptadores, que o painel não pode ter
    from crivo.config_remota import ConfigJuiz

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
    """Lê A e B de uma execução, ou de duas: `base` é A e `nova` é B.

    Lança ErroComparacao, ou ErroIncompativel com tudo o que é diferente. Exige uma sessão sem
    transação aberta: abre e encerra a sua, para todas as consultas verem o mesmo instante. Uma
    execução parada no meio é lida, com menos conversas que o previsto.
    """
    if nova == base:
        raise ErroComparacao(
            "A base e a nova são a mesma execução. Informe duas diferentes, ou uma só que já "
            "tenha os lados A e B."
        )
    with sessao.begin():
        sessao.connection(
            execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}
        )
        lidas = [_ler_execucao(sessao, i) for i in (base, nova) if i is not None]
        _conferir_lados(lidas)
        vereditos = _ler_vereditos(sessao, [lida.dados.id for lida in lidas])
        diferencas = [] if nova is None else _comparar_execucoes(*lidas)
        diferencas += _comparar_avaliadores(vereditos)
        if diferencas:
            raise ErroIncompativel(diferencas)
        primeira, ultima = lidas[0], lidas[-1]
        if nova is None:
            agentes, conversas = primeira.agentes, _ler_conversas(sessao, primeira, vereditos)
        else:
            agentes = {"A": primeira.agentes["A"], "B": ultima.agentes["A"]}
            conversas = _ler_conversas(sessao, primeira, vereditos, "A")
            conversas += _ler_conversas(sessao, ultima, vereditos, "B")
        origem = Origem(
            base=base,
            nova=ultima.dados.id,
            agentes=agentes,
            repeticoes=primeira.dados.repeticoes,
            estado={"A": primeira.dados.estado, "B": ultima.dados.estado},
            intercaladas=nova is None,
        )
        simulado = primeira.dados.modo == "simulado"
        return origem, Entrada(
            regra=primeira.regra,
            simulado=simulado,
            moeda=next((x.dados.moeda for x in lidas if x.dados.com_precos), primeira.dados.moeda),
            cliente_aprovado=simulado or aprovado(primeira.dados.simulador),
            total=sum(lida.total for lida in lidas),
            conversas=tuple(conversas),
        )


def _conferir_lados(lidas: Sequence[_Lida]) -> None:
    if len(lidas) == 1:
        if "B" not in lidas[0].agentes:
            raise ErroComparacao(
                f"A execução {lidas[0].dados.id} só tem o lado A. Informe também a segunda "
                "execução."
            )
        return
    for lida in lidas:
        if "B" in lida.agentes:
            raise ErroComparacao(
                f"A execução {lida.dados.id} já tem os lados A e B e não se junta a outra. "
                "Informe só ela, ou duas execuções de um lado só."
            )


def _comparar_execucoes(base: _Lida, nova: _Lida) -> list[str]:
    """Tudo o que é diferente e não devia. O agente é o que se compara, e por isso não entra."""
    colunas = {
        "semente": "semente",
        "repeticoes": "repetições",
        "tempo_turno_s": "tempo limite por resposta, em segundos",
    }
    diferencas = _comparar_cenarios(base.versoes.values(), nova.versoes.values())
    diferencas += _comparar_simuladores(base.dados, nova.dados)
    for coluna, nome in colunas.items():
        na_base, na_nova = getattr(base.dados, coluna), getattr(nova.dados, coluna)
        if na_base != na_nova:
            diferencas.append(f"{nome}: {na_base} na base e {na_nova} na nova")
    diferencas += _comparar_regras(base.regra, nova.regra)
    # Sem tabela de preços não há custo, e a moeda gravada é só o padrão da coluna.
    if base.dados.com_precos and nova.dados.com_precos and (base.dados.moeda != nova.dados.moeda):
        diferencas.append(f"moeda: {base.dados.moeda} na base e {nova.dados.moeda} na nova")
    return diferencas


def _comparar_cenarios(base: Iterable[Row], nova: Iterable[Row]) -> list[str]:
    na_base = {versao.cenario_id: versao.numero for versao in base}
    na_nova = {versao.cenario_id: versao.numero for versao in nova}
    diferencas = []
    for cenario in sorted(na_base.keys() | na_nova.keys()):
        if cenario not in na_nova:
            diferencas.append(f"só na base: `{cenario}`")
        elif cenario not in na_base:
            diferencas.append(f"só na nova: `{cenario}`")
        elif na_base[cenario] != na_nova[cenario]:
            diferencas.append(
                f"cenário `{cenario}`: versão {na_base[cenario]} na base e {na_nova[cenario]} na "
                "nova"
            )
    return diferencas


def _comparar_simuladores(base: Row, nova: Row) -> list[str]:
    """Só o nome do campo: o valor pode ser uma URL interna."""
    if base.modo != nova.modo:
        clientes = {"simulado": "por roteiro", "llm": "por LLM"}
        return [f"cliente simulado: {clientes[base.modo]} na base e {clientes[nova.modo]} na nova"]
    na_base, na_nova = base.simulador or {}, nova.simulador or {}
    versoes = {
        "versao_prompt": "versão das instruções do cliente",
        "versao_verificador": "versão do verificador do cliente",
    }
    diferentes = sorted(
        campo
        # O nome da variável da chave muda de uma máquina para outra, e o cliente é o mesmo.
        for campo in (na_base.keys() | na_nova.keys()) - {"chave_env"}
        if campo not in na_base or campo not in na_nova or na_base[campo] != na_nova[campo]
    )
    return [
        f"simulador: a {versoes[campo]} é diferente"
        if campo in versoes
        else f"simulador: o campo `{campo}` é diferente"
        for campo in diferentes
    ]


def _comparar_regras(base: RegraComparacao | None, nova: RegraComparacao | None) -> list[str]:
    if base is None or nova is None:
        if base is nova:
            return []
        com, sem = ("nova", "base") if base is None else ("base", "nova")
        return [f"regra: a {sem} é antiga e está sem regra, e a {com} tem uma"]
    # Os outros campos só têm um valor possível.
    nomes = {
        "margem_pp": ("margem", " pp"),
        "minimo_cenarios": ("mínimo de cenários", ""),
        "perda_maxima_pct": ("perda máxima", "%"),
    }
    diferencas = [
        f"{nome}: {getattr(base, campo)}{unidade} na base e {getattr(nova, campo)}{unidade} na nova"
        for campo, (nome, unidade) in nomes.items()
        if getattr(base, campo) != getattr(nova, campo)
    ]
    if set(base.criterios_juiz) != set(nova.criterios_juiz):
        na_base, na_nova = (
            " e ".join(f"`{c}`" for c in regra.criterios_juiz) or "nenhum" for regra in (base, nova)
        )
        diferencas.append(f"critérios do juiz: {na_base} na base e {na_nova} na nova")
    return diferencas


def _ler_execucao(sessao: Session, execucao_id: uuid.UUID) -> _Lida:
    dados = sessao.execute(
        select(
            Execucao.id,
            Execucao.modo,
            Execucao.estado,
            Execucao.semente,
            Execucao.repeticoes,
            Execucao.tempo_turno_s,
            Execucao.moeda,
            Execucao.precos.is_not(None).label("com_precos"),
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


@dataclass(frozen=True)
class JuizLido:
    escondido: str | None  # por que ninguém pode ver ainda; neste caso, o resto fica vazio
    versoes: dict[str, str | None]  # critério -> versão do juiz; nula se não dá para saber
    conversas: dict[str, tuple[ConversaJulgada, ...]]  # critério -> todas as da comparação


def ler_juiz(sessao: Session, origem: Origem, entrada: Entrada, config: "ConfigJuiz") -> JuizLido:
    """O que esta versão exata do juiz já respondeu sobre as conversas comparadas.

    O Ollama não é consultado: o digest do modelo é o gravado com os julgamentos. Se houver mais de
    um, vale o do julgamento mais novo feito com esta configuração, mesmo que falte julgar parte.
    """
    ids = {origem.base, origem.nova}
    if escondido := resultado_do_juiz_escondido(sessao, ids):
        return JuizLido(escondido, {}, {})
    julgamentos = sessao.execute(
        select(
            Julgamento.conversa_id,
            Julgamento.criterio,
            Julgamento.versao_juiz,
            Julgamento.digest_modelo,
            Julgamento.resultado,
        )
        .join(Conversa, Conversa.id == Julgamento.conversa_id)
        .where(Conversa.execucao_id.in_(ids), Julgamento.modelo == config.parametros.modelo)
        .order_by(Julgamento.id.desc())
    ).all()
    versoes = _versoes_do_juiz(julgamentos, config)
    dadas: dict[tuple[str, str], RespostaJuiz] = {
        (str(j.conversa_id), j.criterio): "sem_resposta"
        if j.resultado in (None, "nao_avaliavel")
        else j.resultado
        for j in julgamentos
        if versoes.get(j.criterio) == j.versao_juiz
    }
    com_atendente = set(
        map(
            str,
            sessao.scalars(
                select(Turno.conversa_id)
                .join(Conversa, Conversa.id == Turno.conversa_id)
                .where(Conversa.execucao_id.in_(ids), Turno.papel == "agente")
                .distinct()
            ),
        )
    )

    def responder(conversa: ConversaAvaliada, criterio: str) -> RespostaJuiz | None:
        # As que `juiz reavaliar` nunca julga não podem contar como falta.
        if conversa.situacao == "erro_simulador" or conversa.id not in com_atendente:
            return "sem_resposta"
        return dadas.get((conversa.id, criterio))

    return JuizLido(
        escondido=None,
        versoes=versoes,
        conversas={
            criterio: tuple(
                ConversaJulgada(
                    c.id, c.cenario, c.lado, c.situacao == "valida", responder(c, criterio)
                )
                for c in entrada.conversas
            )
            for criterio in CRITERIOS_JUIZ
        },
    )


def _versoes_do_juiz(julgamentos: Sequence[Row], config: "ConfigJuiz") -> dict[str, str | None]:
    """`julgamentos` do mais novo para o mais antigo."""
    feitas = {(j.criterio, j.versao_juiz) for j in julgamentos}
    candidatas = [
        {c.id: versao_juiz(config, digest, c) for c in CRITERIOS_JUIZ.values()}
        for digest in dict.fromkeys(j.digest_modelo for j in julgamentos)
    ]
    # Sem nenhuma feita, a mais nova ainda serve para dizer que o juiz mudou.
    desta = (versoes for versoes in candidatas if feitas & set(versoes.items()))
    return next(desta, candidatas[0] if candidatas else dict.fromkeys(CRITERIOS_JUIZ))
