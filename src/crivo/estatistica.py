"""Contas da comparação entre versões, só com a biblioteca padrão.

Cada valor recebido é a diferença B - A de um cenário inteiro, já com as repetições resumidas nele.
Repetições do mesmo cenário não são independentes, e juntá-las como se fossem estreitaria o
intervalo sem motivo (Miller, arXiv 2411.00640, seções 3.1 e 4.2).

Os cenários são escritos à mão, e não sorteados: o intervalo só vale para cenários parecidos.
"""

import math
import random
from collections.abc import Sequence
from functools import lru_cache
from statistics import fmean, stdev

# Metades suficientes para esgotar a precisão de um float, partindo de um intervalo de largura 1.
_PASSOS_BISSECAO = 60
# Diferença menor que isto é resto de ponto flutuante, como em 0,3 - 0,1 - 0,2, e não mudança.
_RESTO = 1e-12
_ENUMERAR_ATE = 14  # 2^14 = 16.384 combinações de sinais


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


def _sem_resto(valores: Sequence[float]) -> list[float]:
    piso = _RESTO * max(1.0, *(abs(valor) for valor in valores))
    return [0.0 if abs(valor) <= piso else valor for valor in valores]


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


def _somas_por_sinais(valores: Sequence[float]) -> list[float]:
    """A soma de cada uma das 2^n combinações de sinais."""
    somas = [0.0]
    for valor in valores:
        somas = [soma + parcela for soma in somas for parcela in (valor, -valor)]
    return somas


def troca_de_sinais(
    diferencas: Sequence[float], *, sorteios: int = 20_000, semente: int = 0
) -> float:
    """Valor p, bicaudal, da média das diferenças.

    Se as versões não diferem, o sinal de cada cenário é sorteio. O p é a proporção de sinais com
    soma ao menos tão distante de zero quanto a observada. Com até 14 cenários diferentes de zero,
    todas as combinações são contadas. Acima disso há sorteio, e soma-se 1 em cima e embaixo, para
    o p nunca ser zero (Phipson e Smyth, arXiv 1603.05766).
    """
    if sorteios < 1:
        raise ValueError(f"É necessário ao menos um sorteio: {sorteios}")
    # Trocar o sinal de um zero não muda nada: ele não entra na conta.
    valores = [v for v in _sem_resto(_conferir_valores(diferencas, 1)) if v]
    if not valores:
        return 1.0
    # A folga conta como empate somas iguais que o arredondamento separou.
    limiar = abs(math.fsum(valores)) - 1e-9 * math.fsum(abs(v) for v in valores)
    if len(valores) <= _ENUMERAR_ATE:
        somas = _somas_por_sinais(valores)
        return sum(abs(soma) >= limiar for soma in somas) / len(somas)
    # Somas prontas a cada oito cenários: um byte sorteado escolhe os sinais dos oito.
    blocos = [_somas_por_sinais(valores[i : i + 8]) for i in range(0, len(valores), 8)]
    # Reprodutibilidade, não segurança.
    sorteio = random.Random(semente)  # noqa: S311
    extremos = 0
    for _ in range(sorteios):
        sinais = sorteio.randbytes(len(blocos))
        # O resto da divisão serve ao último bloco: o tamanho dele é potência de 2, que divide 256.
        soma = sum(bloco[b % len(bloco)] for bloco, b in zip(blocos, sinais, strict=True))
        extremos += abs(soma) >= limiar
    return (extremos + 1) / (sorteios + 1)


def holm(valores_p: Sequence[float]) -> list[float]:
    """Valores p ajustados por Holm (1979), na ordem recebida.

    Vale sob qualquer dependência entre as métricas. O menor é multiplicado pela quantidade de
    testes, o seguinte por um a menos, e assim por diante, sem nunca diminuir nem passar de 1.
    """
    if not all(0 <= p <= 1 for p in valores_p):
        raise ValueError("Todo valor p precisa ficar entre 0 e 1")
    ajustados = [0.0] * len(valores_p)
    maior = 0.0
    for posicao, indice in enumerate(sorted(range(len(valores_p)), key=lambda i: valores_p[i])):
        maior = max(maior, min(1.0, (len(valores_p) - posicao) * valores_p[indice]))
        ajustados[indice] = maior
    return ajustados
