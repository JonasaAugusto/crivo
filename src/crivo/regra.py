"""Regra da comparação entre duas versões, fixada antes da primeira conversa. Não usa banco."""

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any, Literal

MARGEM_PADRAO, MARGEM_MINIMA, MARGEM_MAXIMA = 10, 1, 50  # pontos percentuais, inteiros
MINIMO_CENARIOS = 50
PERDA_MAXIMA_PCT = 20  # convenção do projeto, e não regra estatística
CRITERIOS_JUIZ_MAXIMO = 2
_CRITERIO = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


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
    # 1 = sem juiz; 2 = com juiz. Muda também se o método estatístico mudar.
    versao: Literal[1, 2] = 1
    # Critérios do juiz por LLM que podem reprovar, escolhidos antes da primeira conversa.
    criterios_juiz: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.versao) is not int or self.versao not in (1, 2):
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
        self._conferir_juiz()

    def _conferir_juiz(self) -> None:
        criterios = self.criterios_juiz
        if (
            not isinstance(criterios, tuple)
            or not all(isinstance(c, str) and _CRITERIO.fullmatch(c) for c in criterios)
            or len(set(criterios)) != len(criterios)
            or len(criterios) > CRITERIOS_JUIZ_MAXIMO
        ):
            raise ErroRegra(
                f"A regra aceita até {CRITERIOS_JUIZ_MAXIMO} critérios do juiz, sem repetir."
            )
        if (self.versao == 2) != bool(criterios):
            raise ErroRegra("A regra tem critério do juiz na versão 2, e só nela.")


def para_json(regra: RegraComparacao) -> dict[str, Any]:
    """Sem juiz, é a mesma forma de antes de ele existir."""
    dados = asdict(regra)
    criterios = dados.pop("criterios_juiz")
    return dados | {"criterios_juiz": list(criterios)} if criterios else dados


def de_json(dados: Mapping[str, Any]) -> RegraComparacao:
    """Lê a regra gravada. Nada é completado: campo a mais ou a menos lança ErroRegra."""
    campos = {c.name for c in fields(RegraComparacao)}
    if isinstance(dados, Mapping) and set(dados) == campos - {"criterios_juiz"}:
        return RegraComparacao(**dados)
    if (
        not isinstance(dados, Mapping)
        or set(dados) != campos
        or not isinstance(dados["criterios_juiz"], list)
        or not dados["criterios_juiz"]  # a regra sem juiz não tem o campo
    ):
        raise ErroRegra("A regra de comparação gravada não está no formato que este Crivo lê.")
    return RegraComparacao(**dict(dados) | {"criterios_juiz": tuple(dados["criterios_juiz"])})
