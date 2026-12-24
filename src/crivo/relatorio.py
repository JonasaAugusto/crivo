"""A comparação escrita para uma pessoa e para uma máquina.

Só apresenta: o veredito, os motivos e os números vêm prontos em `Comparacao`. Nenhum número
aparece sem o intervalo e o tamanho da amostra. Todo texto de fora (agente, conversa, cenário)
passa por `curto`.
"""

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from crivo.avisos import escolher_aviso
from crivo.calibracao import Calibracao, Taxa
from crivo.cli_ptbr import _limpar
from crivo.comparacao import (
    EXPLICACOES,
    EXPLICACOES_JUIZ,
    Comparacao,
    Entrada,
    FalhaCritica,
    Lado,
    LadoComparado,
    ResultadoJuiz,
    Secundaria,
)
from crivo.dados_pessoais import cortar
from crivo.estatistica import Intervalo
from crivo.regra import RegraComparacao
from crivo.regra import para_json as regra_para_json
from crivo.texto_resumo import _brasileiro, _dinheiro, _inteiro, _plural

if TYPE_CHECKING:
    from crivo.banco.comparacao import Origem

FORMATO = 1  # do JSON; muda se um campo mudar de sentido
TEXTO_MAXIMO = 200
CRITICAS_MOSTRADAS = 20
AGENTE_PLANTADO = "crivo.demo.lanchonete_regressao:responder"
AVISO_PLANTADO = (
    "Demonstração: os 20 pontos de queda foram plantados. O Crivo pôs de propósito um defeito em "
    "uma das versões, que reprova 10 dos 50 cenários da lanchonete com cliente por roteiro. Não é "
    "um defeito que a comparação descobriu."
)
# No log do CI, `##[...]` e `##vso[...]` são ordens em qualquer lugar da linha, e `::` no começo.
_ORDEM_NO_MEIO = re.compile(r"##(?=\w*\[)")
_ORDEM_NO_COMECO = re.compile(r"^(\s*)::")


@dataclass(frozen=True)
class Cabecalho:
    base: str
    nova: str  # igual à base quando A e B estão na mesma execução
    agentes: dict[Lado, str]
    repeticoes: int
    intercaladas: bool
    aviso: str
    faltam_conversas: int = 0
    retomar: tuple[str, ...] = ()  # as execuções que pararam no meio


def montar_cabecalho(origem: "Origem", entrada: Entrada) -> Cabecalho:
    """O mesmo para o comando e para o painel."""
    execucoes = {"A": origem.base, "B": origem.nova}
    return Cabecalho(
        base=str(origem.base),
        nova=str(origem.nova),
        agentes=origem.agentes,
        repeticoes=origem.repeticoes,
        intercaladas=origem.intercaladas,
        aviso=escolher_aviso(origem.agentes, simulado=entrada.simulado),
        faltam_conversas=entrada.total - len(entrada.conversas),
        retomar=tuple(
            dict.fromkeys(
                str(execucoes[lado])
                for lado, estado in origem.estado.items()
                if estado != "concluida"
            )
        ),
    )


def sem_ordem(linha: str) -> str:
    """Separa os sinais que fariam o log do CI obedecer a um texto de fora."""
    return _ORDEM_NO_COMECO.sub(r"\1: :", _ORDEM_NO_MEIO.sub("# #", linha))


def curto(texto: str) -> str:
    """Uma linha, sem caractere de controle ou de direção, e sem partir um dado mascarado."""
    return sem_ordem(cortar(" ".join(_limpar(texto).split()), TEXTO_MAXIMO)) or "(vazio)"


def plantada(cabecalho: Cabecalho) -> bool:
    return AGENTE_PLANTADO in cabecalho.agentes.values()


def _explicacoes(comparacao: Comparacao, limite: int = CRITICAS_MOSTRADAS) -> list[str]:
    """Os textos de `Comparacao.explicacoes`, com a lista de conversas cortada em `limite`."""
    textos = []
    for motivo, texto in zip(comparacao.motivos, comparacao.explicacoes, strict=True):
        if motivo == "falha_critica":
            ids = texto.removesuffix(".").split(", ")
            if len(ids) > limite:
                texto = f"{', '.join(ids[:limite])} e mais {len(ids) - limite}."
        textos.append(texto)
    return textos


def em_ordem(criticas: Sequence[FalhaCritica]) -> list[FalhaCritica]:
    """As que impedem a aprovação primeiro."""
    return sorted(criticas, key=lambda falha: not falha.impede)


@dataclass(frozen=True)
class JuizRelatado:
    """O que o juiz por LLM acrescenta à comparação. Sem ele, nada muda nos relatórios."""

    modelo: str
    codigo: int  # o que o comando devolve: o da comparação, ou 1 se o juiz reprovar
    escondido: str | None = None
    versoes: Mapping[str, str | None] = field(default_factory=dict)
    resultados: tuple[ResultadoJuiz, ...] = ()
    # Por critério, só a que é desta versão e desta pergunta: a de outra não diz o erro deste juiz.
    calibracoes: Mapping[str, Calibracao] = field(default_factory=dict)
    # Critérios com calibração de outra versão.
    mudou: frozenset[str] = frozenset()


def em_json(
    cabecalho: Cabecalho, comparacao: Comparacao, moeda: str, juiz: JuizRelatado | None = None
) -> str:
    """A mesma entrada dá os mesmos bytes. O que não se sabe é `null`, com o campo presente.

    Diferenças e taxas são proporções, de -1 a 1; dinheiro é texto decimal. Lança ValueError com
    número que não é finito.
    """
    criticas = em_ordem(comparacao.criticas)
    dados = {
        "formato": FORMATO,
        "veredito": comparacao.veredito,
        "codigo": comparacao.codigo,
        "motivos": list(comparacao.motivos),
        "explicacoes": _explicacoes(comparacao),
        "base": cabecalho.base,
        "nova": cabecalho.nova,
        "agentes": {lado: curto(agente) for lado, agente in sorted(cabecalho.agentes.items())},
        "repeticoes": cabecalho.repeticoes,
        "intercaladas": cabecalho.intercaladas,
        "aviso": cabecalho.aviso,
        "demonstracao": AVISO_PLANTADO if plantada(cabecalho) else None,
        "faltam_conversas": cabecalho.faltam_conversas,
        "regra": None if comparacao.regra is None else regra_para_json(comparacao.regra),
        "cenarios": comparacao.cenarios if comparacao.lados else None,
        "fora": [curto(cenario) for cenario in comparacao.fora] if comparacao.lados else None,
        "diferenca": _intervalo_json(comparacao.principal),
        "contando_perdidas": _intervalo_json(comparacao.contando_perdidas),
        "faltam": comparacao.faltam,
        "lados": {
            lado: {
                "conversas": deste.conversas,
                "aprovadas": deste.aprovadas,
                "perdidas": deste.perdidas,
            }
            for lado, deste in comparacao.lados.items()
        }
        or None,
        "criticas_total": len(criticas) if comparacao.lados else None,
        "criticas": [_critica_json(falha) for falha in criticas[:CRITICAS_MOSTRADAS]]
        if comparacao.lados
        else None,
        "moeda": curto(moeda),
        "secundarias": [_secundaria_json(medida) for medida in comparacao.secundarias]
        if comparacao.lados
        else None,
    }
    if juiz is not None:
        dados["juiz"] = _juiz_json(juiz)
    return json.dumps(dados, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


def _intervalo_json(intervalo: Intervalo | None) -> dict[str, Any] | None:
    if intervalo is None:
        return None
    minima = intervalo.minima_detectavel
    return {
        "cenarios": intervalo.n,
        "valor": intervalo.media,
        "inferior": intervalo.inferior,
        "superior": intervalo.superior,
        "confianca_pct": 95,
        "metodo": intervalo.metodo,
        "pioraram": intervalo.pioraram,
        "melhoraram": intervalo.melhoraram,
        # Infinita quer dizer que, com tão poucos cenários, nenhuma diferença seria percebida.
        "minima_detectavel": None if minima == math.inf else minima,
    }


def _critica_json(falha: FalhaCritica) -> dict[str, Any]:
    return asdict(falha) | {
        campo: curto(getattr(falha, campo)) for campo in ("cenario", "criterio", "evidencia")
    }


def _secundaria_json(medida: Secundaria) -> dict[str, Any]:
    def valor(numero: float | None) -> float | str | None:
        # Sem intervalo, o número de um cenário só pareceria mais do que é.
        if numero is None or medida.intervalo is None:
            return None
        if medida.unidade == "moeda" and math.isfinite(numero):
            return f"{Decimal(repr(numero)):f}"
        return numero

    return {
        "nome": curto(medida.nome),
        "unidade": medida.unidade,
        "cenarios": medida.cenarios,
        "sem_dado": medida.sem_dado,
        "a": valor(medida.a),
        "b": valor(medida.b),
        "diferenca": valor(medida.diferenca),
        "intervalo": None if medida.intervalo is None else [valor(v) for v in medida.intervalo],
        "p": medida.p,
        "p_holm": medida.p_holm,
    }


TITULOS = {
    "regressao": "Resultado: a versão B piorou",
    "sem_regressao_relevante": "Resultado: sem regressão relevante",
    "inconclusivo": "Resultado: não dá para afirmar",
}
# Sem estes, os números existem, mas não valem como resposta: vão em destaque.
_DESTAQUES = ("sem_regra", "cliente_nao_aprovado")
_EXPLORAR = (
    "O cliente por LLM não passou na medida de confiança, ou não foi medido. Os números servem "
    "para explorar, e não para decidir. Use clientes por roteiro."
)
_CRITICAS_NO_TERMINAL = 2
_CONVERSAS_NO_TERMINAL = 5


def em_texto(cabecalho: Cabecalho, comparacao: Comparacao, moeda: str) -> str:
    """Para o terminal, em até 15 linhas. `moeda` só existe para as três formas serem iguais."""
    linhas = [titulo_das_criticas(comparacao)]
    if ler := ler_primeiro(comparacao, _CONVERSAS_NO_TERMINAL):
        linhas.append(ler)
    for falha in em_ordem(comparacao.criticas)[:_CRITICAS_NO_TERMINAL]:
        linhas.append(
            f"- {curto(falha.cenario)}, {curto(falha.criterio)}: {curto(falha.evidencia)}"
        )
    linhas.append(TITULOS[comparacao.veredito])
    linhas += [f"ATENÇÃO. {texto}" for texto in destaques(comparacao)]
    linhas += frases(cabecalho, comparacao)
    if comparacao.principal is not None:
        diferenca, margem, minima, perdidas = numeros(comparacao)
        linhas += [diferenca, f"{margem}. {minima}", perdidas]
    if plantada(cabecalho):
        linhas.append(AVISO_PLANTADO)
    return "\n".join(linhas)


def titulo_das_criticas(comparacao: Comparacao) -> str:
    if not comparacao.lados:
        return "Falhas críticas: não conferidas, porque a execução não terminou."
    if not comparacao.criticas:
        return "Nenhuma falha crítica nova nem que piorou."
    novas = sum(falha.tipo == "nova" for falha in comparacao.criticas)
    tipos = [_plural(novas, "nova", "novas")] if novas else []
    if pioraram := len(comparacao.criticas) - novas:
        tipos.append(_plural(pioraram, "que piorou", "que pioraram"))
    return f"Falhas críticas: {len(comparacao.criticas)} ({' e '.join(tipos)})"


def ler_primeiro(comparacao: Comparacao, limite: int = CRITICAS_MOSTRADAS) -> str | None:
    if not any(falha.impede for falha in comparacao.criticas):
        return None
    # Com regressão não há motivo, mas as conversas a ler são as mesmas.
    return _explicacoes(replace(comparacao, motivos=("falha_critica",)), limite)[0]


def destaques(comparacao: Comparacao) -> list[str]:
    return [
        f"{EXPLICACOES[motivo]} {_EXPLORAR}"
        if motivo == "cliente_nao_aprovado"
        else EXPLICACOES[motivo]
        for motivo in comparacao.motivos
        if motivo in _DESTAQUES
    ]


def frases(cabecalho: Cabecalho, comparacao: Comparacao) -> list[str]:
    """O resultado em linguagem simples, com uma frase por motivo fora os destaques."""
    regra, principal = comparacao.regra, comparacao.principal
    if comparacao.veredito == "regressao":
        return ["Mesmo no melhor caso do intervalo, B fica abaixo de A."]
    if comparacao.veredito == "sem_regressao_relevante":
        margem = _plural(regra.margem_pp, "ponto", "pontos")
        queda = ["Houve queda, menor que a margem."] if principal.superior < 0 else []
        return [
            *queda,
            f"Se B piorou, foi menos que a margem de {margem}. Isso não quer dizer que as "
            "versões são iguais.",
        ]
    frases = []
    for motivo in comparacao.motivos:
        if motivo == "falha_critica":
            frases.append(
                "Uma falha crítica nova, ou que piorou, nunca deixa aprovar: nem a média nem mais "
                "cenários a compensam."
            )
        elif motivo == "incompleta":
            frases.append(f"{EXPLICACOES[motivo]}{_como_terminar(cabecalho)}")
        elif motivo == "poucos_cenarios":
            comparados = _plural(comparacao.cenarios, "cenário comparável", "cenários comparáveis")
            frases.append(f"Há só {comparados}, e a regra pede ao menos {regra.minimo_cenarios}.")
        elif motivo == "perda_alta":
            perdas = "; ".join(
                f"{lado}, {_inteiro(sum(deste.perdidas.values()))} de {_inteiro(deste.conversas)}"
                for lado, deste in comparacao.lados.items()
            )
            frases.append(
                f"Conversas demais se perderam ({perdas}). O limite por lado é "
                f"{regra.perda_maxima_pct}%."
            )
        elif motivo == "intervalo_largo":
            pior = _pontos(-principal.inferior, regra)
            melhor = (
                f"{_pontos(principal.superior, regra)} melhor"
                if principal.superior > 0
                else "não ter piorado"
            )
            frases.append(
                f"O intervalo é largo demais: a versão B pode estar até {pior} pontos pior ou "
                f"{melhor}."
            )
        elif motivo not in _DESTAQUES:
            frases.append(EXPLICACOES[motivo])
    if falta := _quanto_falta(comparacao):
        frases.append(falta)
    return frases


def _como_terminar(cabecalho: Cabecalho) -> str:
    texto = ""
    if faltam := cabecalho.faltam_conversas:
        texto = (
            f" {'Falta' if faltam == 1 else 'Faltam'} {_plural(faltam, 'conversa', 'conversas')}."
        )
    if cabecalho.retomar:
        comandos = " e ".join(f"crivo retomar {execucao}" for execucao in cabecalho.retomar)
        texto += f" Para continuar: {comandos}"
    return texto


def _quanto_falta(comparacao: Comparacao) -> str | None:
    # Com cliente não aprovado, mais cenários só repetiriam o mesmo problema.
    if comparacao.faltam is None or "cliente_nao_aprovado" in comparacao.motivos:
        return None
    faltam, minimo = comparacao.faltam, comparacao.regra.minimo_cenarios
    if faltam > minimo - comparacao.cenarios:
        cenarios = _plural(faltam, "cenário", "cenários")
        cerca = "Falta cerca de" if faltam == 1 else "Faltam cerca de"
        return f"{cerca} {cenarios}, se a diferença real for zero. É estimativa."
    if faltam == 1:
        return f"Falta 1 cenário comparável para o mínimo de {minimo}."
    return f"Faltam {_inteiro(faltam)} cenários comparáveis para o mínimo de {minimo}."


def numeros(comparacao: Comparacao) -> tuple[str, str, str, str]:
    """Diferença, margem, mínima detectável e a conta com as perdidas. Exige `principal`."""
    regra, principal = comparacao.regra, comparacao.principal
    diferenca = (
        f"Diferença (B - A): {_diferenca(principal.media, regra)} pontos percentuais, em "
        f"{principal.n} cenários; intervalo de 95%: {_de_ate(principal, regra)}"
    )
    margem = (
        "Margem tolerada: nenhuma foi fixada antes da execução"
        if regra is None
        else "Margem tolerada, fixada antes da execução: "
        + _plural(regra.margem_pp, "ponto", "pontos")
    )
    minima = "Diferença mínima detectável: " + (
        f"nenhuma; com {principal.n} cenários, nem a mudança em todos seria percebida"
        if principal.minima_detectavel == math.inf
        else f"{_pontos(principal.minima_detectavel)} pontos, com 80% de chance de percebê-la"
    )
    return diferenca, margem, minima, _com_perdidas(comparacao)


def _com_perdidas(comparacao: Comparacao) -> str:
    if not any(sum(lado.perdidas.values()) for lado in comparacao.lados.values()):
        return "Nenhuma conversa se perdeu"
    outra, regra = comparacao.contando_perdidas, comparacao.regra
    fim = ""
    if regra is not None:
        muda = "depende_das_perdidas" in comparacao.motivos
        fim = "; o resultado muda" if muda else "; mesmo resultado"
    return (
        f"Contando as conversas perdidas como falha: {_diferenca(outra.media, regra)} pontos, em "
        f"{outra.n} cenários; intervalo de 95%: {_de_ate(outra, regra)}{fim}"
    )


def _de_ate(intervalo: Intervalo, regra: RegraComparacao | None) -> str:
    return f"de {_diferenca(intervalo.inferior, regra)} a {_diferenca(intervalo.superior, regra)}"


def _pontos(proporcao: float, regra: RegraComparacao | None = None) -> str:
    """Pontos percentuais com uma casa, ou mais se o arredondamento mudasse a leitura.

    Com margem de 10, -9,96 não pode aparecer como -10,0, nem uma queda pequena como 0,0.
    """
    pontos = 100 * proporcao
    marcos = (0,) if regra is None else (0, regra.margem_pp, -regra.margem_pp)
    for casas in range(1, 7):
        texto = f"{pontos:.{casas}f}"
        if all(
            (pontos > m) - (pontos < m) == (float(texto) > m) - (float(texto) < m) for m in marcos
        ):
            break
    # Resto de ponto flutuante: é o próprio marco.
    else:
        texto = f"{pontos:.1f}"
    return _brasileiro("0.0" if float(texto) == 0 else texto)


def _diferenca(proporcao: float, regra: RegraComparacao | None = None) -> str:
    texto = _pontos(proporcao, regra)
    return texto if texto == "0,0" or texto.startswith("-") else f"+{texto}"


_METODOS = {
    "t": "Intervalo t de Student sobre a diferença de cada cenário. Supõe que a média dessas "
    "diferenças seja quase normal.",
    "poucas_mudancas": "Menos de dez cenários mudaram, e o intervalo t sozinho fingiria certeza. "
    "Por isso a queda também pode chegar ao limite binomial exato da proporção de cenários que "
    "piorou, e só é afirmada se a troca de sinais também a mostrar.",
    "sem_variacao": "A diferença foi a mesma em todos os cenários. O intervalo vem do limite "
    "binomial exato: mesmo sem ver variação, alguns cenários poderiam ser diferentes.",
}
_PREMISSA = (
    "O cenário é a unidade da conta, e não a conversa. O intervalo vale para cenários parecidos "
    "com estes e independentes entre si; eles foram escritos, e não sorteados."
)
_SEPARADAS = (
    "As versões rodaram em momentos diferentes; uma mudança no modelo entre elas pode explicar a "
    "diferença."
)
_PERDAS = {
    "simulador_invalido": "cliente simulado inválido",
    "erro_simulador": "erro do cliente simulado",
    "nao_avaliavel": "critério não avaliável",
}
_NOMES = {"custo": "custo do agente por conversa", "latencia": "latência média do agente"}


TIPOS = {"nova": "Nova", "piorou": "Piorou"}
AVISO_CRITICAS = "Aviso, e não prova de regressão: uma falha em poucas repetições pode ser acaso."
SEM_NUMEROS = "Sem números: o intervalo precisa de ao menos dois cenários comparáveis."
NOTA_DAS_MEDIDAS = (
    "Estas medidas não mudam o resultado. O p é ajustado por Holm, porque são várias; o intervalo "
    "de 95% não é ajustado."
)


def em_markdown(
    cabecalho: Cabecalho, comparacao: Comparacao, moeda: str, juiz: JuizRelatado | None = None
) -> str:
    """O primeiro bloco basta para quem não conhece estatística."""
    partes = ["# Comparação entre versões", "\n".join(_criticas_md(cabecalho, comparacao))]
    if plantada(cabecalho):
        partes.append(_destaque(AVISO_PLANTADO))
    if juiz is not None and juiz.codigo != comparacao.codigo:
        partes.append(_destaque(f"O juiz reprovou a versão B: {_JUIZ_REPROVOU}"))
    partes.append(f"## {TITULOS[comparacao.veredito]}")
    partes += [_destaque(texto) for texto in destaques(comparacao)]
    partes += frases(cabecalho, comparacao)
    if comparacao.lados:
        partes.append(_tabela_dos_lados(comparacao))
        if comparacao.principal is None:
            partes.append(SEM_NUMEROS)
        else:
            partes.append("\n".join(f"- {linha}" for linha in numeros(comparacao)))
        if comparacao.fora:
            fora = _lista([_codigo(cenario) for cenario in comparacao.fora])
            partes.append(f"Fora da conta, sem conversa que valha em um dos lados: {fora}")
        partes += ["## Outras medidas", _tabela_das_medidas(comparacao, moeda)]
        if sem_numero := [nome_da_medida(m) for m in comparacao.secundarias if sem_intervalo(m)]:
            partes.append(
                f"Em um cenário só, e por isso sem intervalo nem número: {_lista(sem_numero)}"
            )
        partes.append(NOTA_DAS_MEDIDAS)
    if juiz is not None:
        partes += [f"## {_TITULO_JUIZ}", _juiz_md(comparacao, juiz)]
    partes += ["## Como ler", "\n".join(f"- {linha}" for linha in como_ler(cabecalho, comparacao))]
    return "\n\n".join(partes) + "\n"


# Como escrever um texto de fora no meio de uma frase.
Escrita = Callable[[str], str]


def _codigo(texto: str, *, tabela: bool = False) -> str:
    """Trecho de código, em que o Markdown não interpreta nada do texto.

    Quem chama põe algo antes na linha: três crases no começo dela abririam um bloco.
    """
    texto = curto(texto)
    if tabela:
        # A barra separa as células até dentro do código, e a escapada depende do que vem antes.
        texto = texto.replace("|", "¦")
    cerca = "`" * (max(map(len, re.findall("`+", texto)), default=0) + 1)
    # O espaço junto da cerca some na leitura.
    folga = " " if "`" in (texto[0], texto[-1]) else ""
    return f"{cerca}{folga}{texto}{folga}{cerca}"


def _lista(itens: Sequence[str]) -> str:
    mostrados = ", ".join(itens[:CRITICAS_MOSTRADAS])
    sobra = len(itens) - CRITICAS_MOSTRADAS
    return f"{mostrados} e mais {sobra}." if sobra > 0 else f"{mostrados}."


def _destaque(texto: str) -> str:
    """Caixa de atenção no GitHub, e citação nos outros leitores."""
    titulo, _, resto = texto.partition(": ")
    return f"> [!WARNING]\n> **{titulo}:** {resto}"


def _criticas_md(cabecalho: Cabecalho, comparacao: Comparacao) -> list[str]:
    linhas = [f"## {titulo_das_criticas(comparacao)}"]
    if not comparacao.criticas:
        return linhas
    if ler := ler_primeiro(comparacao):
        linhas += ["", f"**{ler}**"]
    linhas += [
        "",
        AVISO_CRITICAS,
        "",
    ]
    for falha in em_ordem(comparacao.criticas)[:CRITICAS_MOSTRADAS]:
        linhas += [
            f"- {TIPOS[falha.tipo]}: cenário {_codigo(falha.cenario)}, "
            f"critério {_codigo(falha.criterio)}, {vezes(cabecalho, falha)}.",
            f"  - Conversa: {_codigo(falha.conversa)}",
            f"  - Evidência: {_codigo(falha.evidencia)}",
        ]
        if not falha.impede:
            linhas.append(f"  - {por_que_nao_impede(falha)}")
    if (sobra := len(comparacao.criticas) - CRITICAS_MOSTRADAS) > 0:
        linhas += ["", f"Falhas críticas que não couberam aqui: {sobra}."]
    return linhas


def vezes(cabecalho: Cabecalho, falha: FalhaCritica) -> str:
    repeticoes = _plural(cabecalho.repeticoes, "repetição", "repetições")
    texto = f"falhou em {falha.repeticoes} de {repeticoes} de B"
    return texto + ("; já falhava em A, em proporção menor" if falha.tipo == "piorou" else "")


def por_que_nao_impede(falha: FalhaCritica) -> str:
    if falha.situacao != "valida":
        return (
            "Não impede a aprovação: só foi vista com cliente simulado inválido, e a culpa pode "
            "não ser do agente."
        )
    return (
        "Não impede a aprovação: em A, o critério não foi avaliado em nenhuma conversa com cliente "
        "válido, e não dá para dizer que passava."
    )


def _tabela_dos_lados(comparacao: Comparacao) -> str:
    linhas = ["| Versão | Conversas | Aprovadas | Perdidas |", "|---|---|---|---|"]
    for lado, deste in comparacao.lados.items():
        linhas.append(
            f"| {lado} | {_inteiro(deste.conversas)} | {_inteiro(deste.aprovadas)} | "
            f"{perdidas(deste)} |"
        )
    return "\n".join(linhas)


def perdidas(lado: LadoComparado) -> str:
    motivos = ", ".join(
        f"{_PERDAS[motivo]}: {_inteiro(quantas)}"
        for motivo, quantas in lado.perdidas.items()
        if quantas
    )
    return _inteiro(sum(lado.perdidas.values())) + (f" ({motivos})" if motivos else "")


def _codigo_na_tabela(texto: str) -> str:
    return _codigo(texto, tabela=True)


def nome_da_medida(medida: Secundaria, codigo: Escrita = _codigo_na_tabela) -> str:
    if medida.unidade == "pp":
        return f"critério {codigo(medida.nome)}"
    return _NOMES[medida.nome]


def sem_intervalo(medida: Secundaria) -> bool:
    """Tem valor, mas de um cenário só."""
    return medida.a is not None and medida.b is not None and medida.intervalo is None


def _tabela_das_medidas(comparacao: Comparacao, moeda: str) -> str:
    linhas = [
        "| Medida | Cenários | A | B | Diferença (B - A) | Intervalo de 95% | p ajustado |",
        "|---|---|---|---|---|---|---|",
    ]
    for medida in comparacao.secundarias:
        if sem_intervalo(medida):
            continue
        linhas.append(f"| {nome_da_medida(medida)} | {' | '.join(celulas(medida, moeda))} |")
    return "\n".join(linhas)


def celulas(medida: Secundaria, moeda: str, codigo: Escrita = _codigo_na_tabela) -> list[str]:
    """Cenários, A, B, diferença, intervalo e p."""
    cenarios = _inteiro(medida.cenarios)
    if medida.sem_dado:
        cenarios += f" (falta dado em {_inteiro(medida.sem_dado)})"
    if medida.intervalo is None:
        return [cenarios] + ["não informado"] * 5
    inferior, superior = medida.intervalo
    if medida.p_holm is None:
        p = "poucos cenários para testar"
    else:
        p = "menor que 0,001" if medida.p_holm < 0.001 else _brasileiro(f"{medida.p_holm:.3f}")
    if medida.unidade == "pp":
        valores = [f"{_pontos(medida.a)}%", f"{_pontos(medida.b)}%"]
        valores += [f"{_diferenca(medida.diferenca)} pontos"]
        return [cenarios, *valores, f"de {_diferenca(inferior)} a {_diferenca(superior)}", p]

    def mostrar(valor: float) -> str:
        if medida.unidade == "moeda":
            sigla = moeda if re.fullmatch("[A-Za-z]{1,10}", moeda) else codigo(moeda)
            return _dinheiro(Decimal(repr(valor)), sigla)
        casas = 1 if abs(valor) < 100 else 0
        texto = f"{valor:,.{casas}f}"
        return f"{_brasileiro(texto.removeprefix('-') if not round(valor, casas) else texto)} ms"

    a, b, diferenca = map(mostrar, (medida.a, medida.b, medida.diferenca))
    return [cenarios, a, b, diferenca, f"de {mostrar(inferior)} a {mostrar(superior)}", p]


def como_ler(cabecalho: Cabecalho, comparacao: Comparacao, codigo: Escrita = _codigo) -> list[str]:
    linhas = [f"Versão {lado}: {codigo(a)}" for lado, a in sorted(cabecalho.agentes.items())]
    if comparacao.principal is not None:
        linhas.append(f"Método: {_METODOS[comparacao.principal.metodo]}")
        linhas.append(f"Premissa: {_PREMISSA}")
    linhas.append(
        "Conversa aprovada é a que passou em todos os critérios. A perdida não foi avaliada até "
        "o fim e fica fora da conta principal."
    )
    if not cabecalho.intercaladas:
        linhas.append(_SEPARADAS)
    linhas.append(cabecalho.aviso)
    repeticoes = _plural(cabecalho.repeticoes, "repetição", "repetições")
    origem = f"execução {codigo(cabecalho.base)}"
    if cabecalho.nova != cabecalho.base:
        origem = f"A na {origem}, B na execução {codigo(cabecalho.nova)}"
    linhas.append(f"Origem: {origem}, com {repeticoes} por cenário.")
    return linhas


# O juiz por LLM

_TITULO_JUIZ = "Juiz (LLM), decisão separada da métrica principal"
_JUIZ_REPROVOU = "o comando sai com 1, mesmo com o resultado da métrica principal abaixo."
_JUIZ_MUDOU = "mudou o prompt, o modelo ou um parâmetro do juiz"


def juiz_em_texto(comparacao: Comparacao, juiz: JuizRelatado) -> str:
    linhas = [f"{_TITULO_JUIZ}: {curto(juiz.modelo)}"]
    for titulo, detalhes in _criterios_do_juiz(comparacao, juiz):
        linhas += [f"- {titulo}", *(f"  {detalhe}" for detalhe in detalhes)]
    return "\n".join([*linhas, _efeito_do_juiz(comparacao, juiz)])


def _juiz_md(comparacao: Comparacao, juiz: JuizRelatado) -> str:
    linhas = [f"Modelo: {_codigo(juiz.modelo)}", ""]
    for titulo, detalhes in _criterios_do_juiz(comparacao, juiz, _sem_marcas):
        linhas += [f"- {titulo}", *(f"  - {detalhe}" for detalhe in detalhes)]
    if juiz.resultados:
        linhas.append("")
    return "\n".join([*linhas, _efeito_do_juiz(comparacao, juiz)])


def _sem_marcas(texto: str) -> str:
    """Frase com partes de fora, como o nome de um arquivo, que o Markdown mostra ao pé da letra."""
    return re.sub(r"([\\`*_\[\]<>|!#&])", r"\\\1", curto(texto))


def _efeito_do_juiz(comparacao: Comparacao, juiz: JuizRelatado) -> str:
    if juiz.escondido:
        return f"{juiz.escondido} Até lá, o juiz não muda o resultado da comparação."
    if not any(resultado.situacao == "reprova" for resultado in juiz.resultados):
        return "O juiz não muda o resultado da comparação. Ele só pode reprovar, nunca aprovar."
    if juiz.codigo == comparacao.codigo:
        return "O juiz também reprova a versão B."
    return "O juiz reprovou a versão B: o comando sai com 1."


def _criterios_do_juiz(
    comparacao: Comparacao, juiz: JuizRelatado, escrever: Escrita = curto
) -> list[tuple[str, tuple[str, ...]]]:
    """Por critério, a situação e os detalhes. De fora, só os motivos de não estar calibrado."""
    criterios = []
    for resultado in juiz.resultados:
        detalhes = []
        if resultado.situacao == "reprova":
            situacao = "reprova a versão B"
        elif resultado.situacao == "sem_efeito":
            situacao = "calibrado, e não reprova"
        elif resultado.criterio in juiz.mudou:
            situacao = f"não calibrado: {_JUIZ_MUDOU}; não reprova o CI"
        else:
            situacao = "não calibrado; não reprova o CI"
        detalhes += [escrever(motivo) for motivo in resultado.nao_calibrado]
        for motivo in resultado.motivos:
            # Quem não terminou de julgar não precisa ler que a queda não apareceu.
            if motivo == "queda_nao_mostrada" and resultado.intervalo is None:
                continue
            detalhes.append(EXPLICACOES_JUIZ[motivo])
            if motivo == "faltam_julgamentos":
                detalhes.append(f"Conversas por julgar: {_inteiro(resultado.faltam)}.")
        if resultado.intervalo is not None:
            detalhes.append(_diferenca_do_juiz(comparacao, resultado))
        detalhes += [
            f"{lado}: {_inteiro(deste.passou)} passaram, {_inteiro(deste.falhou)} falharam e "
            f"{_inteiro(deste.sem_resposta)} ficaram sem resposta, de {_inteiro(deste.conversas)}."
            for lado, deste in resultado.lados.items()
        ]
        detalhes.append(_erro_do_juiz(juiz.calibracoes.get(resultado.criterio)))
        if versao := juiz.versoes.get(resultado.criterio):
            detalhes.append(f"Versão do juiz: {versao}")
        criterios.append((f"{resultado.criterio}: {situacao}", tuple(detalhes)))
    return criterios


def _diferenca_do_juiz(comparacao: Comparacao, resultado: ResultadoJuiz) -> str:
    intervalo, regra = resultado.intervalo, comparacao.regra
    confianca = _brasileiro(f"{resultado.confianca_pct:g}")
    return (
        f"Diferença (B - A) nas aprovadas pelo juiz: {_diferenca(intervalo.media, regra)} pontos "
        f"percentuais, em {intervalo.n} cenários; intervalo de {confianca}%: "
        f"{_de_ate(intervalo, regra)}."
    )


def _erro_do_juiz(calibracao: Calibracao | None) -> str:
    if calibracao is None:
        return "Erro do juiz: não medido para esta versão."
    geral = calibracao.geral
    sintetico = calibracao.origem == "sintetica"
    quem = "rótulos sintéticos, que nenhuma pessoa deu" if sintetico else "rótulos de pessoa"
    return (
        f"Erro do juiz, medido com {quem}: "
        f"reprovou {_taxa_com_intervalo(geral.sensibilidade)} das conversas que deviam falhar "
        f"(sensibilidade) e aprovou {_taxa_com_intervalo(geral.especificidade)} das que deviam "
        "passar (especificidade)."
    )


def _taxa_com_intervalo(taxa: Taxa) -> str:
    if taxa.valor is None:
        return "0 de 0"
    valor, inferior, superior = (
        _brasileiro(f"{100 * v:.1f}") for v in (taxa.valor, taxa.inferior, taxa.superior)
    )
    return (
        f"{_inteiro(taxa.acertos)} de {_inteiro(taxa.total)} ({valor}%, intervalo de 95%: de "
        f"{inferior}% a {superior}%)"
    )


def _juiz_json(juiz: JuizRelatado) -> dict[str, Any]:
    def criterio_json(resultado: ResultadoJuiz) -> dict[str, Any]:
        intervalo = _intervalo_json(resultado.intervalo)
        calibracao = juiz.calibracoes.get(resultado.criterio)
        return {
            "criterio": resultado.criterio,
            "versao_juiz": juiz.versoes.get(resultado.criterio),
            "situacao": resultado.situacao,
            "nao_calibrado": [curto(motivo) for motivo in resultado.nao_calibrado],
            "juiz_mudou": resultado.criterio in juiz.mudou,
            "motivos": list(resultado.motivos),
            "faltam": resultado.faltam,
            "lados": {lado: asdict(deste) for lado, deste in resultado.lados.items()} or None,
            "diferenca": intervalo and intervalo | {"confianca_pct": resultado.confianca_pct},
            "erro_do_juiz": calibracao
            and {
                "origem": calibracao.origem,
                "sensibilidade": asdict(calibracao.geral.sensibilidade),
                "especificidade": asdict(calibracao.geral.especificidade),
            },
        }

    return {
        "modelo": curto(juiz.modelo),
        "codigo_final": juiz.codigo,
        "escondido": juiz.escondido,
        "criterios": [criterio_json(resultado) for resultado in juiz.resultados],
    }
