"""Contas da comparação entre versões, só com a biblioteca padrão.

Cada valor recebido é a diferença B - A de um cenário inteiro, já com as repetições resumidas nele.
Repetições do mesmo cenário não são independentes, e juntá-las como se fossem estreitaria o
intervalo sem motivo (Miller, arXiv 2411.00640, seções 3.1 e 4.2).

Os cenários são escritos à mão, e não sorteados: o intervalo só vale para cenários parecidos.
"""

import math
from collections.abc import Sequence
from functools import lru_cache
from statistics import fmean, stdev

# Metades suficientes para esgotar a precisão de um float, partindo de um intervalo de largura 1.
_PASSOS_BISSECAO = 60


def _conferir_probabilidade(valor: float, nome: str) -> None:
    if not 0 < valor < 1:
        raise ValueError(f"{nome} precisa ficar entre 0 e 1, sem incluir os dois: {valor}")


def _conferir_valores(valores: Sequence[float], minimo: int) -> list[float]:
    lista = [float(valor) for valor in valores]
    if len(lista) < minimo:
        raise ValueError(f"São necessários ao menos {minimo} valores; vieram {len(lista)}")
    if not all(math.isfinite(valor) for valor in lista):
        raise ValueError("Há valor infinito ou que não é número")
    return lista


def _dentro_de_t(angulo: float, graus: int) -> float:
    """P(|T| < t), com t = tan(angulo) * raiz(graus).

    Forma fechada para graus inteiros: Abramowitz e Stegun, 26.7.3 (ímpares) e 26.7.4 (pares).
    """
    seno, cosseno = math.sin(angulo), math.cos(angulo)
    if graus % 2:
        soma, termo = 0.0, cosseno
        for k in range(1, graus - 1, 2):
            soma += termo
            termo *= cosseno * cosseno * (k + 1) / (k + 2)
        return 2 / math.pi * (angulo + seno * soma)
    soma, termo = 0.0, 1.0
    for k in range(0, graus - 1, 2):
        soma += termo
        termo *= cosseno * cosseno * (k + 1) / (k + 2)
    return seno * soma


@lru_cache(maxsize=1024)
def quantil_t(p: float, graus: int) -> float:
    """Valor que a t de Student, com `graus` de liberdade, não ultrapassa com probabilidade `p`."""
    _conferir_probabilidade(p, "p")
    if graus < 1:
        raise ValueError(f"Os graus de liberdade começam em 1: {graus}")
    if p < 0.5:
        return -quantil_t(1 - p, graus)
    # Procurar o ângulo, e não o t, mantém a busca em um intervalo limitado.
    menor, maior = 0.0, math.pi / 2
    for _ in range(_PASSOS_BISSECAO):
        meio = (menor + maior) / 2
        if _dentro_de_t(meio, graus) < 2 * p - 1:
            menor = meio
        else:
            maior = meio
    return math.tan((menor + maior) / 2) * math.sqrt(graus)


def intervalo_t(valores: Sequence[float], confianca: float = 0.95) -> tuple[float, float]:
    """Intervalo da média pelo t de Student, um valor por cenário.

    Se todos os valores forem iguais, a largura é zero. Isso não prova que as versões são iguais:
    para taxas de acerto, use `intervalo_pareado`, que trata esse caso.
    """
    lista = _conferir_valores(valores, 2)
    _conferir_probabilidade(confianca, "A confiança")
    media = fmean(lista)
    margem = quantil_t((1 + confianca) / 2, len(lista) - 1) * stdev(lista) / math.sqrt(len(lista))
    return media - margem, media + margem


def _proporcao_com_cauda(k: int, n: int, alvo: float) -> float:
    """Proporção em que P(X >= k), em n casos, chega ao alvo. A chance cresce com ela."""
    # Os logaritmos evitam estouro com n grande.
    combinacoes = [(i, math.log(math.comb(n, i))) for i in range(k, n + 1)]

    def cauda(p: float) -> float:
        sim, nao = math.log(p), math.log1p(-p)
        return math.fsum(math.exp(c + i * sim + (n - i) * nao) for i, c in combinacoes)

    menor, maior = 0.0, 1.0
    for _ in range(_PASSOS_BISSECAO):
        meio = (menor + maior) / 2
        if cauda(meio) < alvo:
            menor = meio
        else:
            maior = meio
    return (menor + maior) / 2


@lru_cache(maxsize=1024)
def limite_binomial(k: int, n: int, confianca: float = 0.95) -> tuple[float, float]:
    """Limites exatos de Clopper e Pearson (1934) para a proporção, com k casos em n."""
    if n < 1 or not 0 <= k <= n:
        raise ValueError(f"São necessários n de 1 em diante e k de 0 a n: k={k}, n={n}")
    _conferir_probabilidade(confianca, "A confiança")
    cauda = (1 - confianca) / 2
    inferior = 0.0 if k == 0 else _proporcao_com_cauda(k, n, cauda)
    # P(X <= k) = cauda é o mesmo que P(X >= k + 1) = 1 - cauda.
    superior = 1.0 if k == n else _proporcao_com_cauda(k + 1, n, 1 - cauda)
    return inferior, superior
