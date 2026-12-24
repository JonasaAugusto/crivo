"""Posições do gráfico do intervalo, conferidas à mão."""

import math
from dataclasses import replace

import pytest

from crivo.estatistica import Intervalo
from crivo.painel.grafico import LARGURA, MARGEM_LATERAL, Grafico, desenhar

BASE = Intervalo(
    n=50,
    media=-0.2,
    desvio=0.4,
    inferior=-0.3,
    superior=-0.1,
    metodo="t",
    pioraram=10,
    melhoraram=0,
    minima_detectavel=0.16,
)


def test_posicoes_de_um_caso():
    # De -30 a 0, de 5 em 5: seis espaços em 440, que começam em 20.
    assert desenhar(BASE, 10) == Grafico(
        zero=460,
        margem=313.3,  # 20 + 440 x 4/6
        diferenca=166.7,  # 20 + 440 x 2/6
        inferior=20,
        superior=313.3,
        marcas=(
            (20, "-30"),
            (93.3, "-25"),
            (166.7, "-20"),
            (240, "-15"),
            (313.3, "-10"),
            (386.7, "-5"),
            (460, "0"),
        ),
    )


@pytest.mark.parametrize("margem", [None, 1, 10, 50, 100])
@pytest.mark.parametrize(
    ("inferior", "media", "superior"),
    [
        (0, 0, 0),
        (-0.2, -0.2, -0.2),
        (-1, 0, 1),
        (-1, -1, -1),
        (1, 1, 1),
        (0.4, 0.5, 0.6),
        (-0.0001, 0, 0.0001),
        (-0.0713, 0.0031, 0.0774),
    ],
)
def test_escala_contem_tudo_e_guarda_a_ordem(inferior, media, superior, margem):
    grafico = desenhar(replace(BASE, inferior=inferior, media=media, superior=superior), margem)
    posicoes = [grafico.zero, grafico.inferior, grafico.diferenca, grafico.superior]
    if margem is None:
        assert grafico.margem is None
    else:
        assert grafico.margem < grafico.zero
        posicoes.append(grafico.margem)
    assert all(MARGEM_LATERAL <= x <= LARGURA - MARGEM_LATERAL for x in posicoes)
    assert grafico.inferior <= grafico.diferenca <= grafico.superior
    marcas = [x for x, _ in grafico.marcas]
    assert marcas == sorted(set(marcas))
    assert 2 <= len(marcas) <= 9
    assert dict((texto, x) for x, texto in grafico.marcas)["0"] == grafico.zero


def test_sinal_sempre_escrito():
    grafico = desenhar(replace(BASE, inferior=-0.1, media=0, superior=0.1), 10)
    assert [texto for _, texto in grafico.marcas] == ["-10", "-5", "0", "+5", "+10"]


def test_sem_intervalo_nao_ha_grafico():
    assert desenhar(None, 10) is None
    for ruim in (math.nan, math.inf, -math.inf):
        assert desenhar(replace(BASE, inferior=ruim), 10) is None
