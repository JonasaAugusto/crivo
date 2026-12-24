"""A comparação escrita para uma pessoa e para uma máquina.

Só apresenta: o veredito, os motivos e os números vêm prontos em `Comparacao`. Nenhum número
aparece sem o intervalo e o tamanho da amostra. Todo texto de fora (agente, conversa, cenário)
passa por `_curto`.
"""

import json
import math
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any

from crivo.cli_ptbr import _limpar
from crivo.comparacao import Comparacao, FalhaCritica, Lado, Secundaria
from crivo.dados_pessoais import cortar
from crivo.estatistica import Intervalo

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
