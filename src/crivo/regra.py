"""Regra da comparação entre duas versões, fixada antes da primeira conversa. Não usa banco."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any, Literal

MARGEM_PADRAO, MARGEM_MINIMA, MARGEM_MAXIMA = 10, 1, 50  # pontos percentuais, inteiros
MINIMO_CENARIOS = 50
PERDA_MAXIMA_PCT = 20  # convenção do projeto, e não regra estatística


class ErroRegra(Exception):
    pass


def _conferir_inteiro(nome: str, valor: object, minimo: int, maximo: int | None = None) -> None:
    # `type`, e não `isinstance`: True é um int para o Python.
    if type(valor) is int and minimo <= valor and (maximo is None or valor <= maximo):
        return
    faixa = f"de {minimo} para cima" if maximo is None else f"entre {minimo} e {maximo}"
    raise ErroRegra(f"{nome} precisa ser um número inteiro {faixa}.")


@dataclass(frozen=True)
class RegraComparacao:
    margem_pp: int = MARGEM_PADRAO
    minimo_cenarios: int = MINIMO_CENARIOS
    perda_maxima_pct: int = PERDA_MAXIMA_PCT
    metrica: Literal["conversa_aprovada"] = "conversa_aprovada"  # passou em todos os critérios
    confianca_pct: Literal[95] = 95
    versao: Literal[1] = 1  # muda se o método estatístico mudar

    def __post_init__(self) -> None:
        if type(self.versao) is not int or self.versao != 1:
            raise ErroRegra("A versão da regra de comparação não é conhecida por este Crivo.")
        _conferir_inteiro(
            "A margem, em pontos percentuais,", self.margem_pp, MARGEM_MINIMA, MARGEM_MAXIMA
        )
        # Só dá para ser mais rigoroso que o padrão, nunca menos.
        _conferir_inteiro("O mínimo de cenários", self.minimo_cenarios, MINIMO_CENARIOS)
        _conferir_inteiro("A perda máxima, em %,", self.perda_maxima_pct, 0, PERDA_MAXIMA_PCT)
        if self.metrica != "conversa_aprovada":
            raise ErroRegra("A métrica principal precisa ser conversa_aprovada.")
        _conferir_inteiro("A confiança, em %,", self.confianca_pct, 95, 95)


def para_json(regra: RegraComparacao) -> dict[str, Any]:
    return asdict(regra)


def de_json(dados: Mapping[str, Any]) -> RegraComparacao:
    """Lê a regra gravada. Nada é completado: campo a mais ou a menos lança ErroRegra."""
    if not isinstance(dados, Mapping) or set(dados) != {c.name for c in fields(RegraComparacao)}:
        raise ErroRegra("A regra de comparação gravada não está no formato que este Crivo lê.")
    return RegraComparacao(**dados)
