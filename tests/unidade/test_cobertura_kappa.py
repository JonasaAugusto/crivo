"""Mede se o intervalo de 95% do kappa contém o valor verdadeiro na proporção prometida.

Semente, tamanhos e faixa foram escritos antes da primeira medida. Se um teste falhar, o que se
troca é o método do intervalo, e nunca a semente ou a faixa.

Suposições do gerador:
- 100 conversas, em 50 cenários independentes entre si, com as versões A e B;
- em metade dos cenários, B repete o rótulo e a resposta de A; nos outros, são sorteios separados;
- a pessoa reprova 40% das conversas, e o juiz fica sem resposta em 4%.
Outras suposições dão outras coberturas.
"""

import random

import pytest

from crivo.calibracao import Par, medir

SEMENTE = 20261224
CONJUNTOS = 1000
CENARIOS = 50
REPETE = 0.5
REPROVA = 0.4
SEM_RESPOSTA = 0.04


def chances(sensibilidade: float, especificidade: float) -> dict[tuple[str, str], float]:
    aprova = 1 - REPROVA
    return {
        ("falhou", "falhou"): REPROVA * sensibilidade,
        ("falhou", "sem_resposta"): REPROVA * SEM_RESPOSTA,
        ("falhou", "passou"): REPROVA * (1 - sensibilidade - SEM_RESPOSTA),
        ("passou", "passou"): aprova * especificidade,
        ("passou", "sem_resposta"): aprova * SEM_RESPOSTA,
        ("passou", "falhou"): aprova * (1 - especificidade - SEM_RESPOSTA),
    }


def kappa_verdadeiro(celulas: dict[tuple[str, str], float]) -> float:
    concorda = celulas["passou", "passou"] + celulas["falhou", "falhou"]
    acaso = sum(
        sum(p for (rotulo, _), p in celulas.items() if rotulo == classe)
        * sum(p for (_, juiz), p in celulas.items() if juiz == classe)
        for classe in ("passou", "falhou")
    )
    return (concorda - acaso) / (1 - acaso)


@pytest.mark.parametrize(
    ("sensibilidade", "especificidade", "perto_de"), [(0.74, 0.84, 0.60), (0.58, 0.72, 0.30)]
)
def test_intervalo_do_kappa_cobre_o_verdadeiro(sensibilidade, especificidade, perto_de):
    celulas = chances(sensibilidade, especificidade)
    verdadeiro = kappa_verdadeiro(celulas)
    assert verdadeiro == pytest.approx(perto_de, abs=0.03)
    sorteio = random.Random(SEMENTE)  # noqa: S311
    respostas, pesos = list(celulas), list(celulas.values())
    cobertos = 0
    for _ in range(CONJUNTOS):
        pares = []
        for cenario in range(CENARIOS):
            a, b = sorteio.choices(respostas, pesos, k=2)
            if sorteio.random() < REPETE:
                b = a
            pares += [Par(f"c{cenario}", "a", *a), Par(f"c{cenario}", "b", *b)]
        inferior, superior = medir(pares).kappa_intervalo
        cobertos += inferior <= verdadeiro <= superior
    cobertura = cobertos / CONJUNTOS
    print(f"kappa verdadeiro {verdadeiro:.3f}: cobertura {cobertura:.1%}")
    assert 0.92 <= cobertura <= 0.98
