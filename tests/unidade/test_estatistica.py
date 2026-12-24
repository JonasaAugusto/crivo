import math

import pytest

from crivo.estatistica import intervalo_t, quantil_t

# Dados do sono, de Student (1908): horas a mais com o remédio 2 em relação ao 1, por paciente.
# Calculados do conjunto `sleep` do R:
# https://github.com/wch/r-source/blob/trunk/src/library/datasets/data/sleep.R
SONO_1 = [0.7, -1.6, -0.2, -1.2, -0.1, 3.4, 3.7, 0.8, 0.0, 2.0]
SONO_2 = [1.9, 0.8, 1.1, 0.1, -0.1, 4.4, 5.5, 1.6, 4.6, 3.4]
SONO = [b - a for a, b in zip(SONO_1, SONO_2, strict=True)]


def acumulada_por_integral(t: float, graus: int, partes: int = 20_000) -> float:
    """P(T < t) por Simpson sobre a densidade: outro caminho, sem a forma fechada do módulo."""
    constante = math.exp(math.lgamma((graus + 1) / 2) - math.lgamma(graus / 2)) / math.sqrt(
        graus * math.pi
    )

    def densidade(x: float) -> float:
        return constante * (1 + x * x / graus) ** (-(graus + 1) / 2)

    passo = t / partes
    pesos = ((4 if i % 2 else 2) * densidade(i * passo) for i in range(1, partes))
    return 0.5 + passo / 3 * (densidade(0) + densidade(t) + math.fsum(pesos))


# https://www.itl.nist.gov/div898/handbook/eda/section3/eda3672.htm
@pytest.mark.parametrize(
    ("graus", "p95", "p975"),
    [
        (1, 6.314, 12.706),
        (5, 2.015, 2.571),
        (9, 1.833, 2.262),
        (29, 1.699, 2.045),
        (49, 1.677, 2.010),
        (99, 1.660, 1.984),
    ],
)
def test_quantil_t_da_tabela_do_nist(graus, p95, p975):
    assert round(quantil_t(0.95, graus), 3) == p95
    assert round(quantil_t(0.975, graus), 3) == p975


@pytest.mark.parametrize("graus", [1, 2, 3, 4, 7, 10, 49, 50, 300])
@pytest.mark.parametrize("p", [0.6, 0.8, 0.975])
def test_quantil_t_confere_com_a_integral_da_densidade(p, graus):
    assert acumulada_por_integral(quantil_t(p, graus), graus) == pytest.approx(p, abs=1e-9)


def test_quantil_t_e_simetrico_e_tem_o_meio_em_zero():
    assert quantil_t(0.2, 7) == pytest.approx(-quantil_t(0.8, 7))
    assert quantil_t(0.5, 7) == pytest.approx(0, abs=1e-12)


@pytest.mark.parametrize(("p", "graus"), [(0, 5), (1, 5), (math.nan, 5), (0.9, 0)])
def test_quantil_t_recusa_entrada_sem_sentido(p, graus):
    with pytest.raises(ValueError):
        quantil_t(p, graus)


def test_intervalo_t_dos_dados_do_sono():
    assert sum(SONO) / 10 == pytest.approx(1.58)
    assert intervalo_t(SONO) == pytest.approx((0.7001, 2.4599), abs=5e-5)


@pytest.mark.parametrize("valores", [[], [1.0], [1.0, math.nan], [1.0, math.inf]])
def test_intervalo_t_recusa_valores_que_nao_servem(valores):
    with pytest.raises(ValueError):
        intervalo_t(valores)


@pytest.mark.parametrize("confianca", [0, 1, 95, math.nan])
def test_intervalo_t_recusa_confianca_fora_de_0_a_1(confianca):
    with pytest.raises(ValueError):
        intervalo_t(SONO, confianca)
