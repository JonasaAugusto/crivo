"""Veredito da comparação entre dois agentes, a partir de conversas já avaliadas.

Função pura: não usa banco, rede nem relógio. É um teste de não inferioridade pelo intervalo: a
margem, fixada antes da primeira conversa, é comparada ao limite inferior da diferença B - A
(Walker e Nowacki, 2011, https://pmc.ncbi.nlm.nih.gov/articles/PMC3019319/).

Não dar para afirmar é um resultado, e não uma falha: na dúvida, o veredito é `inconclusivo`.
"""

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from typing import Literal, get_args

from crivo.contratos import Resultado
from crivo.estatistica import (
    Intervalo,
    cenarios_para_concluir,
    holm,
    intervalo_pareado,
    intervalo_t,
    troca_de_sinais,
)
from crivo.regra import RegraComparacao

Lado = Literal["A", "B"]
Situacao = Literal["valida", "simulador_invalido", "erro_simulador"]
NomeVeredito = Literal["regressao", "sem_regressao_relevante", "inconclusivo"]
Motivo = Literal[
    "falha_critica",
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
# `Comparacao.explicacoes` completa o de falha crítica com as conversas a ler.
EXPLICACOES: dict[Motivo, str] = {
    "falha_critica": "Falha crítica nova ou que piorou",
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
# Com cinco cenários, todos para o mesmo lado, a troca de sinais ainda dá 2/32 = 0,0625.
MINIMO_PARA_P = 6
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
class Secundaria:
    """Média por cenário de um critério, do custo ou da latência. Nunca muda o veredito."""

    nome: str
    unidade: Literal["pp", "moeda", "ms"]  # em "pp", os valores são proporções, de -1 a 1
    cenarios: int  # os que entraram na média
    # Cenários com algum dado faltando. No custo e na latência eles saem da média; em um critério
    # saem só se um dos lados ficar sem nenhuma conversa avaliável.
    sem_dado: int
    a: float | None
    b: float | None
    diferenca: float | None
    intervalo: tuple[float, float] | None  # não é ajustado para várias métricas
    p: float | None
    p_holm: float | None


@dataclass(frozen=True)
class FalhaCritica:
    """Critério crítico que falhou em B e não em A, ou que falhou mais em B, no mesmo cenário."""

    cenario: str
    criterio: str
    conversa: str  # a primeira de B em que falhou, de preferência com cliente válido
    evidencia: str
    repeticoes: int  # em quantas conversas de B falhou
    situacao: Situacao
    tipo: Literal["nova", "piorou"]
    # Vista com cliente válido em B, e com o critério avaliado também em A. Impede a aprovação.
    impede: bool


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
    secundarias: tuple[Secundaria, ...]

    @property
    def codigo(self) -> int:
        return CODIGOS[self.veredito]

    @property
    def explicacoes(self) -> tuple[str, ...]:
        """O texto de cada motivo, na mesma ordem."""
        # Uma conversa pode ter falhado em mais de um critério.
        ler = ", ".join(dict.fromkeys(f.conversa for f in self.criticas if f.impede))
        return tuple(
            f"{EXPLICACOES[motivo]}: leia as conversas {ler}."
            if motivo == "falha_critica"
            else EXPLICACOES[motivo]
            for motivo in self.motivos
        )


@dataclass(frozen=True)
class CenarioComparado:
    cenario: str
    # Proporção de conversas aprovadas; None = nenhuma conversa válida naquele lado.
    a: float | None
    b: float | None
    situacao: Literal["piorou", "igual", "melhorou", "fora"]
    repeticao: int  # a mais útil para abrir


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


def _taxa(conversas: Iterable[ConversaAvaliada], *, contar_perdidas: bool) -> Fraction | None:
    contam = [c for c in conversas if contar_perdidas or _perda(c) is None]
    return Fraction(sum(map(_aprovada, contam)), len(contam)) if contam else None


def _taxas(
    grupos: Mapping[str, _PorLado], *, contar_perdidas: bool
) -> dict[str, tuple[Fraction, Fraction]]:
    """Taxa de A e de B em cada cenário que tem conversa nos dois lados."""
    taxas = {}
    for cenario, lados in grupos.items():
        a, b = (_taxa(lados[lado], contar_perdidas=contar_perdidas) for lado in _LADOS)
        if a is not None and b is not None:
            taxas[cenario] = (a, b)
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


def _critica(lados: _PorLado, criterio: str) -> FalhaCritica | None:
    """A falha de B a mostrar, ou None se não houve ou se não é pior que a de A."""
    avaliados = {
        lado: [(c, k) for c in lados[lado] for k in c.criterios if k.id == criterio]
        for lado in _LADOS
    }
    falhas = {
        lado: [(c, k) for c, k in avaliados[lado] if k.resultado == "falhou"] for lado in _LADOS
    }
    if not falhas["B"]:
        return None
    # Com cliente inválido a culpa pode não ser do agente: essas não entram na taxa de falha.
    validas = {
        lado: [
            k.resultado == "falhou"
            for c, k in avaliados[lado]
            if c.situacao == "valida" and k.resultado != "nao_avaliavel"
        ]
        for lado in _LADOS
    }
    if any(validas["B"]):
        em_b = Fraction(sum(validas["B"]), len(validas["B"]))
        em_a = Fraction(sum(validas["A"]), len(validas["A"])) if validas["A"] else Fraction()
        if em_b <= em_a:
            return None
        tipo, impede = ("piorou" if em_a else "nova"), bool(validas["A"])
    elif falhas["A"]:
        return None
    else:
        tipo, impede = "nova", False
    # `min` fica com a primeira repetição entre as de cliente válido.
    conversa, avaliado = min(falhas["B"], key=lambda par: par[0].situacao != "valida")
    return FalhaCritica(
        cenario=conversa.cenario,
        criterio=criterio,
        conversa=conversa.id,
        evidencia=avaliado.evidencia,
        repeticoes=len(falhas["B"]),
        situacao=conversa.situacao,
        tipo=tipo,
        impede=impede,
    )


def _criticas(grupos: Mapping[str, _PorLado]) -> tuple[FalhaCritica, ...]:
    achadas = (
        _critica(lados, criterio)
        for lados in grupos.values()
        for criterio in sorted(c.id for c in (lados["B"] or lados["A"])[0].criterios if c.critico)
    )
    return tuple(falha for falha in achadas if falha is not None)


# O valor de uma conversa na métrica, ou None se ela não o tem.
_Medida = Callable[[ConversaAvaliada], Fraction | None]


def _medida_do_criterio(nome: str) -> _Medida:
    def medir(conversa: ConversaAvaliada) -> Fraction | None:
        resultado = next(c.resultado for c in conversa.criterios if c.id == nome)
        return None if resultado == "nao_avaliavel" else Fraction(resultado == "passou")

    return medir


def _custo(conversa: ConversaAvaliada) -> Fraction | None:
    return None if conversa.custo is None else Fraction(conversa.custo)


def _latencia(conversa: ConversaAvaliada) -> Fraction | None:
    return None if conversa.latencia_ms is None else Fraction(conversa.latencia_ms)


def _secundaria(
    nome: str,
    unidade: Literal["pp", "moeda", "ms"],
    cenarios: Iterable[_PorLado],
    medir: _Medida,
) -> Secundaria:
    pares: list[tuple[Fraction, Fraction]] = []
    sem_dado = 0
    for lados in cenarios:
        # Com cliente inválido, o valor diz mais do cliente que do agente.
        medidas = [[medir(c) for c in lados[lado] if c.situacao == "valida"] for lado in _LADOS]
        presentes = [[v for v in deste if v is not None] for deste in medidas]
        falta = any(None in deste for deste in medidas) or not all(presentes)
        sem_dado += falta
        # Custo que falta não se estima pelas outras repetições: podem ser justo as mais baratas.
        if all(presentes) and (unidade == "pp" or not falta):
            a, b = (sum(deste, Fraction()) / len(deste) for deste in presentes)
            pares.append((a, b))
    diferencas = [float(b - a) for a, b in pares]
    intervalo = None
    if len(diferencas) >= 2 and unidade == "pp":
        pareado = intervalo_pareado(diferencas)
        intervalo = (pareado.inferior, pareado.superior)
    elif len(diferencas) >= 2:
        intervalo = intervalo_t(diferencas)
    return Secundaria(
        nome=nome,
        unidade=unidade,
        cenarios=len(pares),
        sem_dado=sem_dado,
        a=_media(a for a, _ in pares),
        b=_media(b for _, b in pares),
        diferenca=_media(b - a for a, b in pares),
        intervalo=intervalo,
        p=troca_de_sinais(diferencas) if diferencas else None,
        p_holm=None,
    )


def _secundarias(grupos: Mapping[str, _PorLado]) -> tuple[Secundaria, ...]:
    do_criterio: dict[str, list[_PorLado]] = defaultdict(list)
    for lados in grupos.values():
        for criterio in (lados["A"] or lados["B"])[0].criterios:
            do_criterio[criterio.id].append(lados)
    todos = list(grupos.values())
    metricas = [
        (_secundaria(nome, "pp", do_criterio[nome], _medida_do_criterio(nome)), do_criterio[nome])
        for nome in sorted(do_criterio)
    ]
    metricas.append((_secundaria("custo", "moeda", todos, _custo), todos))
    metricas.append((_secundaria("latencia", "ms", todos, _latencia), todos))
    # Quem entra na família é decidido pelo desenho do conjunto, e não pelo que se observou. Por
    # isso a métrica sem nenhum dado continua contando, como p = 1.
    familia = [i for i, (_, desenho) in enumerate(metricas) if len(desenho) >= MINIMO_PARA_P]
    valores_p = [metricas[i][0].p for i in familia]
    ajustados = dict(zip(familia, holm([1.0 if p is None else p for p in valores_p]), strict=True))
    return tuple(
        replace(m, p_holm=None if m.p is None else ajustados[i])
        if i in ajustados
        else replace(m, p=None)
        for i, (m, _) in enumerate(metricas)
    )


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
            secundarias=(),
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
    criticas = _criticas(grupos)
    # Uma falha só pode ser acaso, e por isso não cria regressão. Mas nunca deixa aprovar.
    if any(falha.impede for falha in criticas) and (motivos or conclusao != "regressao"):
        motivos.insert(0, "falha_critica")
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
        criticas=criticas,
        secundarias=_secundarias(grupos),
    )


def cenarios_comparados(entrada: Entrada) -> tuple[CenarioComparado, ...]:
    """Cada cenário com as taxas que entram na diferença principal, do pior para o melhor.

    Primeiro os que pioraram, da maior queda para a menor; depois os que ficaram fora da conta, os
    que melhoraram e os iguais. Vazio se a execução estiver incompleta, como em `comparar`.
    """
    _conferir(entrada.conversas)
    if len(entrada.conversas) < entrada.total:
        return ()
    grupos = _por_cenario(entrada.conversas)
    taxas = _taxas(grupos, contar_perdidas=False)
    ordenados = []
    for cenario, lados in grupos.items():
        a, b = (_taxa(lados[lado], contar_perdidas=False) for lado in _LADOS)
        diferenca = Fraction()
        if cenario not in taxas:
            grupo, situacao = 1, "fora"
        elif diferenca := b - a:
            grupo, situacao = (0, "piorou") if diferenca < 0 else (2, "melhorou")
        else:
            grupo, situacao = 3, "igual"
        comparado = CenarioComparado(
            cenario=cenario,
            a=None if a is None else float(a),
            b=None if b is None else float(b),
            situacao=situacao,
            repeticao=_repeticao_a_abrir(lados),
        )
        ordenados.append(((grupo, diferenca, cenario), comparado))
    return tuple(comparado for _, comparado in sorted(ordenados, key=lambda par: par[0]))


def _repeticao_a_abrir(lados: _PorLado) -> int:
    """A primeira que melhor explica a queda. A conversa perdida de B só serve se não há falha."""
    aprovadas_em_a = {c.repeticao for c in lados["A"] if _aprovada(c)}
    nao_aprovadas = [c for c in lados["B"] if not _aprovada(c)]
    falhas = [c.repeticao for c in nao_aprovadas if _perda(c) is None]
    perdidas = [c.repeticao for c in nao_aprovadas if _perda(c) is not None]
    candidatas = (
        [r for r in falhas if r in aprovadas_em_a],
        falhas,
        [r for r in perdidas if r in aprovadas_em_a],
        [c.repeticao for lado in _LADOS for c in lados[lado]],
    )
    return min(next(filter(None, candidatas)))


# O juiz por LLM. Só pode reprovar: nada daqui aprova nem troca "não dá para afirmar" por aprovação.

RespostaJuiz = Literal["passou", "falhou", "sem_resposta"]
SituacaoJuiz = Literal["reprova", "sem_efeito", "nao_calibrado"]
MotivoJuiz = Literal[
    "nao_declarado",
    "comparacao_sem_condicao",
    "faltam_julgamentos",
    "muitas_sem_resposta",
    "queda_nao_mostrada",
]
EXPLICACOES_JUIZ: dict[MotivoJuiz, str] = {
    "nao_declarado": "O critério não foi declarado antes da primeira conversa, com "
    "`crivo rodar --criterio-juiz`. É só informativo.",
    "comparacao_sem_condicao": "A comparação principal não tem condição de decidir nada: veja os "
    "motivos dela.",
    "faltam_julgamentos": "Falta julgar conversas com esta versão do juiz. Os números só aparecem "
    "quando não faltar nenhuma.",
    "muitas_sem_resposta": "O juiz ficou sem resposta válida em conversas demais de pelo menos um "
    "dos lados.",
    "queda_nao_mostrada": "O intervalo não mostra uma queda maior que a margem.",
}
SEM_RESPOSTA_MAXIMA_PCT = 20  # por lado; convenção do projeto
_IMPEDEM_O_JUIZ: frozenset[Motivo] = frozenset(
    {"incompleta", "sem_regra", "poucos_cenarios", "perda_alta", "cliente_nao_aprovado"}
)


@dataclass(frozen=True)
class ConversaJulgada:
    id: str
    cenario: str
    lado: Lado
    valida: bool  # False = o cliente simulado falhou: fica fora da conta, como na principal
    resposta: RespostaJuiz | None  # None = falta julgar


@dataclass(frozen=True)
class EntradaJuiz:
    criterio: str
    conversas: tuple[ConversaJulgada, ...]  # todas as da comparação, julgadas ou não
    nao_calibrado: tuple[str, ...]  # os motivos; vazio = calibrado para esta versão do juiz


@dataclass(frozen=True)
class LadoJulgado:
    conversas: int  # as válidas
    passou: int
    falhou: int
    sem_resposta: int


@dataclass(frozen=True)
class ResultadoJuiz:
    criterio: str
    situacao: SituacaoJuiz
    nao_calibrado: tuple[str, ...]
    motivos: tuple[MotivoJuiz, ...]  # tudo o que impede de reprovar, além da calibração
    faltam: int  # conversas sem julgamento
    lados: dict[Lado, LadoJulgado]  # vazio se faltar algum julgamento ou a execução não terminou
    intervalo: Intervalo | None
    confianca_pct: float


def comparar_juiz(
    base: Comparacao, entradas: Iterable[EntradaJuiz], regra: RegraComparacao | None
) -> tuple[ResultadoJuiz, ...]:
    """O que cada critério do juiz mostra, e se ele pode reprovar. `base` não muda.

    Para reprovar, até o melhor caso do intervalo precisa ser uma queda maior que a margem. É mais
    que o exigido da métrica principal, porque o juiz também erra.
    """
    entradas = tuple(entradas)
    if len({entrada.criterio for entrada in entradas}) != len(entradas):
        raise ValueError("Há critério do juiz repetido")
    declarados = () if regra is None else regra.criterios_juiz
    # Dois critérios são duas chances de alarme falso: cada um usa metade dela (Bonferroni).
    confianca = 1 - 0.05 / max(1, len(declarados))
    return tuple(
        _julgar_criterio(base, entrada, regra, entrada.criterio in declarados, confianca)
        for entrada in entradas
    )


def codigo_com_juiz(base: Comparacao, resultados: Iterable[ResultadoJuiz]) -> int:
    """1 se algum critério reprova. Se não, o código da comparação principal, sem tocar nele."""
    reprova = any(resultado.situacao == "reprova" for resultado in resultados)
    return CODIGOS["regressao"] if reprova else base.codigo


def _julgar_criterio(
    base: Comparacao,
    entrada: EntradaJuiz,
    regra: RegraComparacao | None,
    declarado: bool,
    confianca: float,
) -> ResultadoJuiz:
    motivos: list[MotivoJuiz] = [] if declarado else ["nao_declarado"]
    if regra is None or _IMPEDEM_O_JUIZ & set(base.motivos):
        motivos.append("comparacao_sem_condicao")
    # A que nem chegou aqui também falta: sem ela, a taxa seria de uma parte escolhida.
    previstas = sum(lado.conversas for lado in base.lados.values())
    faltam = sum(c.resposta is None for c in entrada.conversas)
    faltam += max(0, previstas - len(entrada.conversas))
    if faltam:
        motivos.append("faltam_julgamentos")
    lados: dict[Lado, LadoJulgado] = {}
    intervalo = None
    if base.lados and not faltam:
        validas = [c for c in entrada.conversas if c.valida]
        for lado in _LADOS:
            respostas = Counter(c.resposta for c in validas if c.lado == lado)
            lados[lado] = LadoJulgado(
                conversas=respostas.total(),
                passou=respostas["passou"],
                falhou=respostas["falhou"],
                sem_resposta=respostas["sem_resposta"],
            )
        if any(
            lado.sem_resposta * 100 > SEM_RESPOSTA_MAXIMA_PCT * lado.conversas
            for lado in lados.values()
        ):
            motivos.append("muitas_sem_resposta")
        diferencas = _diferencas_do_juiz(validas)
        if len(diferencas) >= 2:
            intervalo = intervalo_pareado(diferencas, confianca)
    if regra is None or intervalo is None or intervalo.superior >= -regra.margem_pp / 100:
        motivos.append("queda_nao_mostrada")
    situacao: SituacaoJuiz = "sem_efeito" if motivos else "reprova"
    return ResultadoJuiz(
        criterio=entrada.criterio,
        situacao="nao_calibrado" if entrada.nao_calibrado else situacao,
        nao_calibrado=entrada.nao_calibrado,
        motivos=tuple(motivos),
        faltam=faltam,
        lados=lados,
        intervalo=intervalo,
        confianca_pct=100 * confianca,
    )


def _diferencas_do_juiz(conversas: Iterable[ConversaJulgada]) -> list[float]:
    """B menos A em cada cenário com resposta dos dois lados, em ordem fixa."""
    grupos: dict[str, dict[Lado, list[bool]]] = defaultdict(lambda: {"A": [], "B": []})
    for c in conversas:
        if c.resposta != "sem_resposta":
            grupos[c.cenario][c.lado].append(c.resposta == "passou")
    return [
        float(Fraction(sum(b), len(b)) - Fraction(sum(a), len(a)))
        for a, b in (tuple(grupos[cenario].values()) for cenario in sorted(grupos))
        if a and b
    ]
