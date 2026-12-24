"""Veredito da comparação entre dois agentes, a partir de conversas já avaliadas.

Função pura: não usa banco, rede nem relógio. É um teste de não inferioridade pelo intervalo: a
margem, fixada antes da primeira conversa, é comparada ao limite inferior da diferença B - A
(Walker e Nowacki, 2011, https://pmc.ncbi.nlm.nih.gov/articles/PMC3019319/).

Não dar para afirmar é um resultado, e não uma falha: na dúvida, o veredito é `inconclusivo`.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from typing import Literal, get_args

from crivo.contratos import Resultado
from crivo.estatistica import Intervalo, cenarios_para_concluir, intervalo_pareado
from crivo.regra import RegraComparacao

Lado = Literal["A", "B"]
Situacao = Literal["valida", "simulador_invalido", "erro_simulador"]
NomeVeredito = Literal["regressao", "sem_regressao_relevante", "inconclusivo"]
Motivo = Literal[
    "incompleta",
    "sem_regra",
    "poucos_cenarios",
    "perda_alta",
    "intervalo_largo",
    "depende_das_perdidas",
    "cliente_nao_aprovado",
]
CODIGOS: dict[NomeVeredito, int] = {
    "sem_regressao_relevante": 0,
    "regressao": 1,
    "inconclusivo": 2,
}
EXPLICACOES: dict[Motivo, str] = {
    "incompleta": "A execução não terminou. Os números só aparecem quando todas as conversas "
    "previstas acabarem.",
    "sem_regra": "Sem regra: a execução é antiga e não gravou uma margem antes da primeira "
    "conversa. Os números são só informativos.",
    "poucos_cenarios": "Há menos cenários comparáveis que o mínimo da regra.",
    "perda_alta": "Conversas demais se perderam em pelo menos um dos lados.",
    "intervalo_largo": "O intervalo é largo demais para a margem: cabem nele uma queda relevante "
    "e nenhuma queda.",
    "depende_das_perdidas": "O resultado muda se as conversas perdidas contarem como falha.",
    "cliente_nao_aprovado": "Comparação não confiável: o cliente simulado por LLM não foi "
    "aprovado na medida e pode reprovar o agente sem culpa dele. Mais cenários não resolvem.",
}
_LADOS: tuple[Lado, ...] = get_args(Lado)


@dataclass(frozen=True)
class CriterioAvaliado:
    id: str
    resultado: Resultado
    critico: bool
    evidencia: str


@dataclass(frozen=True)
class ConversaAvaliada:
    id: str
    cenario: str
    lado: Lado
    repeticao: int
    situacao: Situacao
    criterios: tuple[CriterioAvaliado, ...]
    # Só do agente; None = não informado, que é diferente de zero.
    custo: Decimal | None
    latencia_ms: float | None


@dataclass(frozen=True)
class Entrada:
    regra: RegraComparacao | None  # None = execução anterior à regra
    simulado: bool
    moeda: str
    cliente_aprovado: bool  # cliente por roteiro: sempre True
    total: int  # conversas previstas, nos dois lados
    conversas: tuple[ConversaAvaliada, ...]  # as concluídas


@dataclass(frozen=True)
class LadoComparado:
    conversas: int
    aprovadas: int
    perdidas: dict[str, int]
    # Média das taxas dos cenários comparados: a de B menos a de A é a diferença principal.
    taxa: float | None


@dataclass(frozen=True)
class FalhaCritica:
    """Critério crítico que falhou em B e não em A, no mesmo cenário."""

    cenario: str
    criterio: str
    conversa: str  # a primeira de B em que falhou, de preferência com cliente válido
    evidencia: str
    repeticoes: int  # em quantas conversas de B falhou
    situacao: Situacao


@dataclass(frozen=True)
class Comparacao:
    veredito: NomeVeredito
    motivos: tuple[Motivo, ...]
    regra: RegraComparacao | None
    lados: dict[Lado, LadoComparado]  # vazio se a execução estiver incompleta
    cenarios: int
    fora: tuple[str, ...]  # sem conversa válida em um dos lados
    principal: Intervalo | None
    contando_perdidas: Intervalo | None
    faltam: int | None  # nunca zero nem negativo
    # Cada uma aparece por si: a melhora de outro critério, ou da média, não a esconde.
    criticas: tuple[FalhaCritica, ...]

    @property
    def codigo(self) -> int:
        return CODIGOS[self.veredito]


# As conversas de um cenário em cada lado.
_PorLado = Mapping[Lado, list[ConversaAvaliada]]


def _perda(conversa: ConversaAvaliada) -> str | None:
    """Por que a conversa não entra na taxa, ou None se entra.

    Uma falha não salva a conversa que tem outro critério não avaliável: contar só as falhas
    puniria a versão que informa menos.
    """
    if conversa.situacao != "valida":
        return conversa.situacao
    if any(c.resultado == "nao_avaliavel" for c in conversa.criterios):
        return "nao_avaliavel"
    return None


def _aprovada(conversa: ConversaAvaliada) -> bool:
    return _perda(conversa) is None and all(c.resultado == "passou" for c in conversa.criterios)


def _conferir(conversas: Iterable[ConversaAvaliada]) -> None:
    ids: set[str] = set()
    vagas: set[tuple[str, str, int]] = set()
    criterios: dict[str, set[tuple[str, bool]]] = {}
    for c in conversas:
        if c.lado not in _LADOS:
            raise ValueError(f"Lado desconhecido na conversa {c.id}: {c.lado}")
        if c.situacao not in get_args(Situacao):
            raise ValueError(f"Situação desconhecida na conversa {c.id}: {c.situacao}")
        vaga = (c.cenario, c.lado, c.repeticao)
        if c.id in ids or vaga in vagas:
            raise ValueError(f"Conversa repetida: {c.id}")
        ids.add(c.id)
        vagas.add(vaga)
        desta = {(criterio.id, criterio.critico) for criterio in c.criterios}
        # Sem critério, toda conversa seria aprovada.
        if not desta or len({nome for nome, _ in desta}) != len(c.criterios):
            raise ValueError(f"A conversa {c.id} está sem critérios ou com critério repetido")
        if any(criterio.resultado not in get_args(Resultado) for criterio in c.criterios):
            raise ValueError(f"Resultado desconhecido na conversa {c.id}")
        if criterios.setdefault(c.cenario, desta) != desta:
            raise ValueError(f"O cenário {c.cenario} tem critérios diferentes entre as conversas")


def _por_cenario(conversas: Iterable[ConversaAvaliada]) -> dict[str, _PorLado]:
    """Em ordem fixa, para a ordem de chegada não mudar nada."""
    grupos: dict[str, _PorLado] = defaultdict(lambda: {"A": [], "B": []})
    for c in sorted(conversas, key=lambda c: (c.cenario, c.lado, c.repeticao)):
        grupos[c.cenario][c.lado].append(c)
    return dict(grupos)


def _taxas(
    grupos: Mapping[str, _PorLado], *, contar_perdidas: bool
) -> dict[str, tuple[Fraction, Fraction]]:
    """Taxa de A e de B em cada cenário que tem conversa nos dois lados."""
    taxas = {}
    for cenario, lados in grupos.items():
        par = []
        for lado in _LADOS:
            contam = [c for c in lados[lado] if contar_perdidas or _perda(c) is None]
            if contam:
                par.append(Fraction(sum(map(_aprovada, contam)), len(contam)))
        if len(par) == 2:
            taxas[cenario] = (par[0], par[1])
    return taxas


def _intervalo(taxas: Mapping[str, tuple[Fraction, Fraction]]) -> Intervalo | None:
    if len(taxas) < 2:
        return None
    return intervalo_pareado([float(b - a) for a, b in taxas.values()])


def _media(valores: Iterable[Fraction]) -> float | None:
    lista = list(valores)
    return float(sum(lista, Fraction()) / len(lista)) if lista else None


def _lado(
    conversas: list[ConversaAvaliada], taxas_dos_cenarios: Iterable[Fraction]
) -> LadoComparado:
    perdas = Counter(_perda(c) for c in conversas)
    return LadoComparado(
        conversas=len(conversas),
        aprovadas=sum(map(_aprovada, conversas)),
        perdidas={
            motivo: perdas[motivo]
            for motivo in ("simulador_invalido", "erro_simulador", "nao_avaliavel")
        },
        taxa=_media(taxas_dos_cenarios),
    )


def _falhas(conversas: Iterable[ConversaAvaliada], criterio: str) -> list[FalhaCritica]:
    achadas = [
        FalhaCritica(c.cenario, criterio, c.id, avaliado.evidencia, 0, c.situacao)
        for c in conversas
        for avaliado in c.criterios
        if avaliado.id == criterio and avaliado.resultado == "falhou"
    ]
    # A ordenação é estável: entre as de cliente válido, fica a da primeira repetição.
    return sorted(achadas, key=lambda falha: falha.situacao != "valida")


def _criticas(grupos: Mapping[str, _PorLado]) -> tuple[FalhaCritica, ...]:
    novas = []
    for lados in grupos.values():
        criterios = (lados["B"] or lados["A"])[0].criterios
        for criterio in sorted(c.id for c in criterios if c.critico):
            em_a, em_b = _falhas(lados["A"], criterio), _falhas(lados["B"], criterio)
            # Falha de A com cliente inválido não esconde uma de B com cliente válido.
            if em_b and (not em_a or em_b[0].situacao == "valida" != em_a[0].situacao):
                novas.append(replace(em_b[0], repeticoes=len(em_b)))
    return tuple(novas)


def _concluir(intervalo: Intervalo, margem: float) -> NomeVeredito:
    # A margem vem primeiro: queda detectável, mas menor que ela, não é regressão relevante.
    if intervalo.inferior > -margem:
        return "sem_regressao_relevante"
    return "regressao" if intervalo.superior < 0 else "inconclusivo"


def comparar(entrada: Entrada) -> Comparacao:
    """Compara B com A. Lança ValueError se as conversas não formarem uma comparação."""
    _conferir(entrada.conversas)
    if not 0 < entrada.total >= len(entrada.conversas):
        raise ValueError(f"São {len(entrada.conversas)} conversas para {entrada.total} previstas")
    regra = entrada.regra
    # Todos os motivos que impedem a conclusão, e não só o primeiro.
    motivos: list[Motivo] = []
    if regra is None:
        motivos.append("sem_regra")
    if not entrada.cliente_aprovado:
        motivos.append("cliente_nao_aprovado")
    if len(entrada.conversas) < entrada.total:
        # Sem nenhum número: ninguém espia o parcial e para quando convém.
        return Comparacao(
            veredito="inconclusivo",
            motivos=("incompleta", *motivos),
            regra=regra,
            lados={},
            cenarios=0,
            fora=(),
            principal=None,
            contando_perdidas=None,
            faltam=None,
            criticas=(),
        )

    grupos = _por_cenario(entrada.conversas)
    taxas = _taxas(grupos, contar_perdidas=False)
    principal = _intervalo(taxas)
    contando_perdidas = _intervalo(_taxas(grupos, contar_perdidas=True))
    lados = {
        lado: _lado(
            [c for grupo in grupos.values() for c in grupo[lado]],
            [par[posicao] for par in taxas.values()],
        )
        for posicao, lado in enumerate(_LADOS)
    }

    conclusao: NomeVeredito = "inconclusivo"
    faltam: list[int] = []
    if regra is not None:
        margem = regra.margem_pp / 100
        if len(taxas) < regra.minimo_cenarios:
            motivos.append("poucos_cenarios")
            faltam.append(regra.minimo_cenarios - len(taxas))
        if any(
            sum(lado.perdidas.values()) * 100 > regra.perda_maxima_pct * lado.conversas
            for lado in lados.values()
        ):
            motivos.append("perda_alta")
        if principal is not None:
            conclusao = _concluir(principal, margem)
            if conclusao == "inconclusivo":
                motivos.append("intervalo_largo")
                faltam.append(cenarios_para_concluir(principal, margem) - len(taxas))
            if contando_perdidas is None or _concluir(contando_perdidas, margem) != conclusao:
                motivos.append("depende_das_perdidas")
    # A conta supõe diferença real zero e pode pedir menos cenários do que já existem.
    faltam = [quantos for quantos in faltam if quantos > 0]
    return Comparacao(
        veredito="inconclusivo" if motivos else conclusao,
        motivos=tuple(motivos),
        regra=regra,
        lados=lados,
        cenarios=len(taxas),
        fora=tuple(cenario for cenario in grupos if cenario not in taxas),
        principal=principal,
        contando_perdidas=contando_perdidas,
        faltam=max(faltam, default=None),
        criticas=_criticas(grupos),
    )
