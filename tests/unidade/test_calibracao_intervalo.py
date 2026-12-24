"""Mede o intervalo pareado em comparações simuladas, com a verdade conhecida.

Semente, tamanhos e limites foram escritos no plano 04-01, antes da primeira medida. Se um teste
falhar, o que se investiga é a conta: trocar a semente ou o limite até passar anularia a prova.

Suposições do gerador:
- cada comparação sorteia cenários novos, independentes entre si;
- a chance de a conversa ser aprovada varia entre cenários, por igual entre 0,4 e 1;
- dentro de um cenário, as repetições são sorteios independentes com a chance dele;
- nenhuma conversa se perde.
Outras suposições dão outras taxas.
"""

import math
import random
from collections.abc import Callable

from crivo.estatistica import Intervalo, intervalo_pareado

SEMENTE = 20261223
COMPARACOES = 1000
CENARIOS = 50
REPETICOES = 3
MARGEM = 0.10

# Chance de aprovação do mesmo cenário em A e em B.
Chances = Callable[[random.Random], tuple[float, float]]


def mesma_versao(sorteio: random.Random) -> tuple[float, float]:
    chance = sorteio.uniform(0.4, 1)
    return chance, chance


def iguais_so_na_media(sorteio: random.Random) -> tuple[float, float]:
    """A muda para melhor em uns cenários e para pior em outros, e a média esperada é a mesma."""
    chances = [sorteio.uniform(0.4, 1), sorteio.uniform(0.4, 1)]
    sorteio.shuffle(chances)
    return chances[0], chances[1]


def queda_igual_em_todos(queda: float) -> Chances:
    def chances(sorteio: random.Random) -> tuple[float, float]:
        chance = sorteio.uniform(0.4, 1)
        return chance, chance - queda

    return chances


def queda_concentrada(sorteio: random.Random) -> tuple[float, float]:
    """A acerta sempre. Em 10% dos cenários, B erra sempre; nos outros, nada muda."""
    return 1.0, 0.0 if sorteio.random() < 0.1 else 1.0


def conversas(sorteio: random.Random, chance: float, repeticoes: int) -> list[bool]:
    return [sorteio.random() < chance for _ in range(repeticoes)]


def taxa_de(
    condicao: Callable[[Intervalo], bool], chances: Chances, semente: int = SEMENTE
) -> float:
    """Proporção das comparações simuladas em que o intervalo atende à condição."""
    sorteio = random.Random(semente)  # noqa: S311
    vezes = 0
    for _ in range(COMPARACOES):
        diferencas = []
        for _ in range(CENARIOS):
            a, b = (sum(conversas(sorteio, c, REPETICOES)) for c in chances(sorteio))
            diferencas.append(b / REPETICOES - a / REPETICOES)
        vezes += condicao(intervalo_pareado(diferencas))
    return vezes / COMPARACOES


def exclui_zero(i: Intervalo) -> bool:
    return i.inferior > 0 or i.superior < 0


def aprova_na_margem(i: Intervalo) -> bool:
    return i.inferior > -MARGEM


def afirma_queda(i: Intervalo) -> bool:
    return i.superior < 0


def p_mcnemar(so_a: int, so_b: int) -> float:
    """McNemar exato: entre os pares que discordam, cada lado teria metade."""
    n = so_a + so_b
    cauda = sum(math.comb(n, i) for i in range(min(so_a, so_b) + 1))
    return min(1.0, 2 * cauda / 2**n)


def falso_alarme_por_repeticao(semente: int = SEMENTE, repeticoes: int = 10) -> float:
    """O jeito errado: cada repetição tratada como um par independente."""
    sorteio = random.Random(semente)  # noqa: S311
    alarmes = 0
    for _ in range(COMPARACOES):
        so_a = so_b = 0
        for _ in range(CENARIOS):
            a, b = (conversas(sorteio, c, repeticoes) for c in iguais_so_na_media(sorteio))
            so_a += sum(x and not y for x, y in zip(a, b, strict=True))
            so_b += sum(y and not x for x, y in zip(a, b, strict=True))
        alarmes += p_mcnemar(so_a, so_b) < 0.05
    return alarmes / COMPARACOES


def test_versao_comparada_com_ela_mesma():
    assert 0.03 <= taxa_de(exclui_zero, mesma_versao) <= 0.07


def test_versoes_diferentes_mas_iguais_na_media():
    assert 0.03 <= taxa_de(exclui_zero, iguais_so_na_media) <= 0.07


def test_queda_do_tamanho_da_margem_quase_nunca_e_aprovada():
    # O nominal é 2,5%: só a ponta de baixo do intervalo importa.
    assert taxa_de(aprova_na_margem, queda_igual_em_todos(MARGEM)) <= 0.05


def test_queda_concentrada_em_poucos_cenarios_nao_e_aprovada():
    # Só passaria sem nenhuma inversão, o que tem chance de 0,9^50 = 0,5%.
    assert taxa_de(aprova_na_margem, queda_concentrada) <= 0.02


def test_queda_de_20_pontos_e_percebida():
    assert taxa_de(afirma_queda, queda_igual_em_todos(0.20)) >= 0.80


def test_controle_tratar_repeticao_como_independente_da_alarme_falso():
    assert falso_alarme_por_repeticao() > 0.07
