"""Onde cada coisa fica no gráfico do intervalo. Só posições: o desenho é do modelo."""

import math
from dataclasses import dataclass

from crivo.estatistica import Intervalo

LARGURA = 480
MARGEM_LATERAL = 20
_PASSOS = (1, 2, 5, 10, 20, 25, 50)  # em pontos percentuais


@dataclass(frozen=True)
class Grafico:
    """Posições horizontais, de 0 a LARGURA."""

    zero: float
    margem: float | None  # None = execução sem regra
    diferenca: float
    inferior: float
    superior: float
    marcas: tuple[tuple[float, str], ...]  # a escala, em pontos percentuais


def desenhar(intervalo: Intervalo | None, margem_pp: float | None) -> Grafico | None:
    """A escala sempre contém o zero, a margem, a diferença e o intervalo."""
    if intervalo is None:
        return None
    # Sem arredondar, 100 x -0,2 passaria de -20 e pediria uma marca a mais.
    diferenca, inferior, superior = (
        round(100 * valor, 9) for valor in (intervalo.media, intervalo.inferior, intervalo.superior)
    )
    if not all(map(math.isfinite, (diferenca, inferior, superior))):
        return None
    presentes = [0, diferenca, inferior, superior]
    if margem_pp is not None:
        presentes.append(-margem_pp)
    menor, maior = min(presentes), max(presentes)
    passo = next((p for p in _PASSOS if maior - menor <= 6 * p), _PASSOS[-1])
    primeira, ultima = math.floor(menor / passo), math.ceil(maior / passo)
    if primeira == ultima:
        primeira, ultima = primeira - 1, ultima + 1

    def posicao(pontos: float) -> float:
        parte = (pontos / passo - primeira) / (ultima - primeira)
        return round(MARGEM_LATERAL + parte * (LARGURA - 2 * MARGEM_LATERAL), 1)

    marcas = [passo * n for n in range(primeira, ultima + 1)]
    return Grafico(
        zero=posicao(0),
        margem=None if margem_pp is None else posicao(-margem_pp),
        diferenca=posicao(diferenca),
        inferior=posicao(inferior),
        superior=posicao(superior),
        marcas=tuple((posicao(m), f"{m:+d}" if m else "0") for m in marcas),
    )
