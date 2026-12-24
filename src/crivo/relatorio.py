"""A comparação escrita para uma pessoa e para uma máquina.

Só apresenta: o veredito, os motivos e os números vêm prontos em `Comparacao`. Nenhum número
aparece sem o intervalo e o tamanho da amostra. Todo texto de fora (agente, conversa, cenário)
passa por `_curto`.
"""

import json
import math
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from typing import Any

from crivo.cli_ptbr import _limpar
from crivo.comparacao import EXPLICACOES, Comparacao, FalhaCritica, Lado, Secundaria
from crivo.dados_pessoais import cortar
from crivo.estatistica import Intervalo
from crivo.regra import RegraComparacao
from crivo.texto_resumo import _brasileiro, _inteiro, _plural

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


def sem_ordem(linha: str) -> str:
    """Separa os sinais que fariam o log do CI obedecer a um texto de fora."""
    return _ORDEM_NO_COMECO.sub(r"\1: :", _ORDEM_NO_MEIO.sub("# #", linha))


def _curto(texto: str) -> str:
    """Uma linha, sem caractere de controle ou de direção, e sem partir um dado mascarado."""
    return sem_ordem(cortar(" ".join(_limpar(texto).split()), TEXTO_MAXIMO)) or "(vazio)"


def _plantada(cabecalho: Cabecalho) -> bool:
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


def _em_ordem(criticas: Sequence[FalhaCritica]) -> list[FalhaCritica]:
    """As que impedem a aprovação primeiro."""
    return sorted(criticas, key=lambda falha: not falha.impede)


def em_json(cabecalho: Cabecalho, comparacao: Comparacao, moeda: str) -> str:
    """A mesma entrada dá os mesmos bytes. O que não se sabe é `null`, com o campo presente.

    Diferenças e taxas são proporções, de -1 a 1; dinheiro é texto decimal. Lança ValueError com
    número que não é finito.
    """
    criticas = _em_ordem(comparacao.criticas)
    dados = {
        "formato": FORMATO,
        "veredito": comparacao.veredito,
        "codigo": comparacao.codigo,
        "motivos": list(comparacao.motivos),
        "explicacoes": _explicacoes(comparacao),
        "base": cabecalho.base,
        "nova": cabecalho.nova,
        "agentes": {lado: _curto(agente) for lado, agente in sorted(cabecalho.agentes.items())},
        "repeticoes": cabecalho.repeticoes,
        "intercaladas": cabecalho.intercaladas,
        "aviso": cabecalho.aviso,
        "demonstracao": AVISO_PLANTADO if _plantada(cabecalho) else None,
        "faltam_conversas": cabecalho.faltam_conversas,
        "regra": None if comparacao.regra is None else asdict(comparacao.regra),
        "cenarios": comparacao.cenarios if comparacao.lados else None,
        "fora": [_curto(cenario) for cenario in comparacao.fora] if comparacao.lados else None,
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
        "moeda": _curto(moeda),
        "secundarias": [_secundaria_json(medida) for medida in comparacao.secundarias]
        if comparacao.lados
        else None,
    }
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
        campo: _curto(getattr(falha, campo)) for campo in ("cenario", "criterio", "evidencia")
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
        "nome": _curto(medida.nome),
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


_TITULOS = {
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
    linhas = [_titulo_das_criticas(comparacao)]
    if ler := _ler_primeiro(comparacao, _CONVERSAS_NO_TERMINAL):
        linhas.append(ler)
    for falha in _em_ordem(comparacao.criticas)[:_CRITICAS_NO_TERMINAL]:
        linhas.append(
            f"- {_curto(falha.cenario)}, {_curto(falha.criterio)}: {_curto(falha.evidencia)}"
        )
    linhas.append(_TITULOS[comparacao.veredito])
    linhas += [f"ATENÇÃO. {texto}" for texto in _destaques(comparacao)]
    linhas += _frases(cabecalho, comparacao)
    if comparacao.principal is not None:
        diferenca, margem, minima, perdidas = _numeros(comparacao)
        linhas += [diferenca, f"{margem}. {minima}", perdidas]
    if _plantada(cabecalho):
        linhas.append(AVISO_PLANTADO)
    return "\n".join(linhas)


def _titulo_das_criticas(comparacao: Comparacao) -> str:
    if not comparacao.lados:
        return "Falhas críticas: não conferidas, porque a execução não terminou."
    if not comparacao.criticas:
        return "Nenhuma falha crítica nova nem que piorou."
    novas = sum(falha.tipo == "nova" for falha in comparacao.criticas)
    tipos = [_plural(novas, "nova", "novas")] if novas else []
    if pioraram := len(comparacao.criticas) - novas:
        tipos.append(_plural(pioraram, "que piorou", "que pioraram"))
    return f"Falhas críticas: {len(comparacao.criticas)} ({' e '.join(tipos)})"


def _ler_primeiro(comparacao: Comparacao, limite: int = CRITICAS_MOSTRADAS) -> str | None:
    if not any(falha.impede for falha in comparacao.criticas):
        return None
    # Com regressão não há motivo, mas as conversas a ler são as mesmas.
    return _explicacoes(replace(comparacao, motivos=("falha_critica",)), limite)[0]


def _destaques(comparacao: Comparacao) -> list[str]:
    return [
        f"{EXPLICACOES[motivo]} {_EXPLORAR}"
        if motivo == "cliente_nao_aprovado"
        else EXPLICACOES[motivo]
        for motivo in comparacao.motivos
        if motivo in _DESTAQUES
    ]


def _frases(cabecalho: Cabecalho, comparacao: Comparacao) -> list[str]:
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


def _numeros(comparacao: Comparacao) -> tuple[str, str, str, str]:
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
