import itertools
import math
import random
from fractions import Fraction
from statistics import fmean, stdev

import pytest

from crivo.estatistica import (
    cenarios_para_concluir,
    holm,
    intervalo_pareado,
    intervalo_t,
    limite_binomial,
    quantil_t,
    troca_de_sinais,
)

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


def test_limite_binomial_da_documentacao_do_scipy():
    # https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats._result_classes.BinomTestResult.proportion_ci.html
    esperado = (0.05819170033997342, 0.26739600249700846)
    assert limite_binomial(7, 50) == pytest.approx(esperado, abs=1e-12)


@pytest.mark.parametrize("n", [1, 2, 50, 2000])
def test_limite_binomial_nos_extremos_tem_formula_direta(n):
    # Sem nenhum caso, a chance é (1 - p)^n, que iguala 0,025 em p = 1 - 0,025^(1/n).
    limite = 1 - 0.025 ** (1 / n)
    assert limite_binomial(0, n) == pytest.approx((0, limite), abs=1e-12)
    assert limite_binomial(n, n) == pytest.approx((1 - limite, 1), abs=1e-12)
    assert limite_binomial(0, n)[0] == 0
    assert limite_binomial(n, n)[1] == 1


def test_limite_binomial_sem_nenhum_caso_em_50():
    assert limite_binomial(0, 50)[1] == pytest.approx(0.07112, abs=5e-6)


@pytest.mark.parametrize(("k", "n"), [(1, 2), (2, 50), (9, 50), (30, 41)])
def test_limite_binomial_confere_com_soma_em_fracoes(k, n):
    """A definição, com inteiros exatos e somando pela outra ponta: cada cauda vale 2,5%."""

    def ate(limite: int, proporcao: float) -> float:
        p = Fraction(proporcao)
        return float(sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(limite + 1)))

    inferior, superior = limite_binomial(k, n)
    assert 1 - ate(k - 1, inferior) == pytest.approx(0.025, abs=1e-12)
    assert ate(k, superior) == pytest.approx(0.025, abs=1e-12)


@pytest.mark.parametrize(("k", "n"), [(0, 0), (-1, 5), (6, 5)])
def test_limite_binomial_recusa_contagem_impossivel(k, n):
    with pytest.raises(ValueError):
        limite_binomial(k, n)


# Só todos os sinais iguais, para um lado ou para o outro, chegam à soma observada: 2 em 2^n.
@pytest.mark.parametrize(("n", "esperado"), [(1, 1), (5, 2 / 32), (6, 2 / 64), (14, 2 / 2**14)])
@pytest.mark.parametrize("zeros", [0, 44])
def test_troca_de_sinais_unanime(n, zeros, esperado):
    assert troca_de_sinais([-1.0] * n + [0.0] * zeros) == esperado
    assert troca_de_sinais([1.0] * n + [0.0] * zeros) == esperado


def test_troca_de_sinais_sem_diferenca_da_1():
    assert troca_de_sinais([0.0] * 50) == 1


def test_resto_de_ponto_flutuante_nao_conta_como_mudanca():
    resto = 0.3 - 0.1 - 0.2
    assert resto != 0
    assert troca_de_sinais([resto] * 6) == 1


def test_troca_de_sinais_confere_com_enumeracao_em_fracoes():
    """Terços repetidos empatam muito, e é nos empates que o ponto flutuante erraria."""
    tercos = [-1, -2, 3, -1, 1, -3, -2, -2, 1, -1]
    alcance = abs(sum(tercos))
    combinacoes = list(itertools.product((1, -1), repeat=len(tercos)))
    chegam = sum(
        abs(sum(s * v for s, v in zip(c, tercos, strict=True))) >= alcance for c in combinacoes
    )
    assert troca_de_sinais([v / 3 for v in tercos]) == chegam / len(combinacoes)


def test_troca_de_sinais_dos_dados_do_sono():
    # A mesma contagem em décimos inteiros. Nenhuma diferença é negativa: só chegam à soma os
    # sinais todos iguais, com o zero de qualquer lado, ou 4 em 2^10.
    decimos = [12, 24, 13, 13, 0, 10, 18, 8, 46, 14]
    chegam = sum(
        abs(sum(s * v for s, v in zip(c, decimos, strict=True))) >= sum(decimos)
        for c in itertools.product((1, -1), repeat=10)
    )
    assert chegam == 4
    assert troca_de_sinais(SONO) == chegam / 2**10


@pytest.mark.parametrize("n", [15, 16, 17, 50])
def test_sorteio_de_sinais_confere_com_a_binomial(n):
    """Valores -1 e 1: a soma depende só de quantos são positivos, e o p exato é binomial."""
    positivos = n // 3
    distancia = n - 2 * positivos
    exato = sum(math.comb(n, i) for i in range(n + 1) if abs(2 * i - n) >= distancia) / 2**n
    p = troca_de_sinais([1.0] * positivos + [-1.0] * (n - positivos))
    # Quatro erros-padrão de 20.000 sorteios.
    assert p == pytest.approx(exato, abs=4 * math.sqrt(exato * (1 - exato) / 20_000) + 1e-4)


def test_sorteio_de_sinais_se_repete_e_nunca_da_zero():
    valores = [-1.0] * 50
    assert troca_de_sinais(valores, sorteios=999) == 1 / 1000
    mistos = [(-1) ** i * i / 40 - 0.1 for i in range(40)]
    assert troca_de_sinais(mistos, semente=7) == troca_de_sinais(mistos, semente=7)
    assert troca_de_sinais(mistos, semente=7) != troca_de_sinais(mistos, semente=8)


@pytest.mark.parametrize("valores", [[], [math.nan], [math.inf, 1.0]])
def test_troca_de_sinais_recusa_valores_que_nao_servem(valores):
    with pytest.raises(ValueError):
        troca_de_sinais(valores)


def test_troca_de_sinais_exige_sorteio():
    with pytest.raises(ValueError):
        troca_de_sinais([1.0], sorteios=0)


def test_holm_na_ordem_recebida():
    # 0,005 x 4 = 0,02; 0,01 x 3 = 0,03; 0,03 x 2 = 0,06; 0,04 x 1 não pode ficar abaixo de 0,06.
    # É a mesma conta do R: pmin(1, cummax((n + 1 - i) * p[o]))[ro], em p.adjust.
    assert holm([0.01, 0.04, 0.03, 0.005]) == pytest.approx([0.03, 0.06, 0.06, 0.02])


def test_holm_nos_extremos():
    assert holm([]) == []
    assert holm([0.2]) == [0.2]
    assert holm([0.9, 0.8]) == [1, 1]
    assert holm([0.02, 0.02]) == pytest.approx([0.04, 0.04])


@pytest.mark.parametrize("p", [-0.1, 1.1, math.nan])
def test_holm_recusa_o_que_nao_e_probabilidade(p):
    with pytest.raises(ValueError):
        holm([0.5, p])


def cinquenta(pioraram: int, melhoraram: int = 0) -> list[float]:
    return [-1.0] * pioraram + [1.0] * melhoraram + [0.0] * (50 - pioraram - melhoraram)


def test_intervalo_pareado_com_dez_mudancas_usa_o_t():
    # Desvio = raiz(50 x 0,2 x 0,8 / 49) = 0,40406; dividido por raiz(50), 0,05714.
    # Com 49 graus: 2,0096 x 0,05714 = 0,1148 e (2,0096 + 0,8489) x 0,05714 = 0,1633.
    i = intervalo_pareado(cinquenta(10))
    assert (i.metodo, i.n, i.pioraram, i.melhoraram) == ("t", 50, 10, 0)
    assert (i.media, i.desvio) == pytest.approx((-0.2, 0.40406), abs=5e-6)
    assert (i.inferior, i.superior) == pytest.approx((-0.315, -0.085), abs=5e-4)
    assert i.minima_detectavel == pytest.approx(0.163, abs=5e-4)
    assert intervalo_pareado(cinquenta(9)).metodo == "poucas_mudancas"


def test_nenhuma_mudanca_nao_vira_certeza():
    i = intervalo_pareado(cinquenta(0))
    assert (i.metodo, i.media, i.desvio) == ("sem_variacao", 0, 0)
    assert (i.inferior, i.superior) == pytest.approx((-0.0711, 0.0711), abs=5e-5)


def test_duas_mudancas_alargam_o_intervalo_do_t():
    i = intervalo_pareado(cinquenta(2))
    assert intervalo_t(cinquenta(2))[0] == pytest.approx(-0.096, abs=5e-4)
    # Limite binomial superior de 2 em 50: 0,137.
    assert i.inferior == pytest.approx(-0.137, abs=5e-4)
    assert i.superior == intervalo_t(cinquenta(2))[1]


def test_queda_so_e_afirmada_com_seis_cenarios_unanimes():
    assert intervalo_t(cinquenta(5))[1] < 0  # o t sozinho já afirmaria
    assert intervalo_pareado(cinquenta(5)).superior == 0
    assert intervalo_pareado(cinquenta(6)).superior < 0


def test_poucas_mudancas_so_alargam():
    for pioraram in range(10):
        for melhoraram in range(10 - pioraram):
            if pioraram + melhoraram:
                diferencas = cinquenta(pioraram, melhoraram)
                i, (inferior, superior) = intervalo_pareado(diferencas), intervalo_t(diferencas)
                assert i.metodo == "poucas_mudancas"
                assert i.inferior <= inferior and i.superior >= superior
                assert i.inferior <= i.media <= i.superior


def test_tudo_diferente_para_o_mesmo_lado():
    piora, melhora = intervalo_pareado([-1.0] * 50), intervalo_pareado([1.0] * 50)
    assert (piora.metodo, piora.pioraram) == ("sem_variacao", 50)
    # c + u(1 - c), com c = -1 e u = 0,07112.
    assert (piora.inferior, piora.superior) == pytest.approx((-1, -1 + 2 * 0.07112), abs=5e-5)
    assert (melhora.inferior, melhora.superior) == pytest.approx((1 - 2 * 0.07112, 1), abs=5e-5)


def test_metade_piora_e_metade_melhora_nao_conclui_nada():
    i = intervalo_pareado(cinquenta(25, 25))
    assert i.metodo == "t"
    assert i.inferior < -0.25 and i.superior > 0.25


@pytest.mark.parametrize(
    "diferencas", [[0, 0], [-1, 0], [1, -1], [0, 0, 0], [-1, -1, -1, 0, 0], [-1 / 3, 0, 0, 0]]
)
def test_poucas_observacoes_nunca_concluem(diferencas):
    i = intervalo_pareado(diferencas)
    assert -1 <= i.inferior < -0.5
    assert 0 <= i.superior <= 1
    assert i.minima_detectavel == math.inf


def test_resto_de_ponto_flutuante_nao_muda_o_intervalo():
    resto = 0.3 - 0.1 - 0.2
    assert intervalo_pareado([resto] * 2 + [0.0] * 48) == intervalo_pareado(cinquenta(0))
    assert intervalo_pareado([-1.0] * 9 + [resto] * 41) == intervalo_pareado(cinquenta(9))
    # 1 - 2/3 e 1/3 diferem no último dígito, mas são a mesma diferença.
    assert intervalo_pareado([1 - 2 / 3, 1 / 3] * 25).metodo == "sem_variacao"


@pytest.mark.parametrize(
    "diferencas", [[], [0.0], [0.0, math.nan], [0.0, -math.inf], [0.0, 1.01], [-1.01, 0.0]]
)
def test_intervalo_pareado_recusa_valores_que_nao_servem(diferencas):
    with pytest.raises(ValueError):
        intervalo_pareado(diferencas)


@pytest.mark.parametrize("n", [6, 50, 200])
def test_minima_detectavel_com_poucas_mudancas_da_80_por_cento_de_seis(n):
    minima = intervalo_pareado([0.0] * n).minima_detectavel
    menos_de_seis = sum(math.comb(n, i) * minima**i * (1 - minima) ** (n - i) for i in range(6))
    assert 1 - menos_de_seis == pytest.approx(0.8, abs=1e-9)


def test_cenarios_para_concluir_pelo_t():
    """O N devolvido é o menor que satisfaz N >= (t(0,975) + t(0,80))^2 (s / margem)^2."""

    def pedido(n: int) -> float:
        return ((quantil_t(0.975, n - 1) + quantil_t(0.8, n - 1)) * i.desvio / 0.1) ** 2

    i = intervalo_pareado(cinquenta(10))
    n = cenarios_para_concluir(i, 0.1)
    assert pedido(n) <= n
    assert pedido(n - 1) > n - 1
    # Só com a normal: (1,960 + 0,842)^2 x 0,16327 / 0,01 = 128,1.
    assert 129 <= n <= 132


def test_cenarios_para_concluir_da_80_por_cento_de_chance():
    """Simulação: diferença real zero, com o tamanho e o desvio da conta. Semente 20261223."""
    n = cenarios_para_concluir(intervalo_pareado(cinquenta(10, 10)), 0.25)
    desvio = stdev(cinquenta(10, 10))
    sorteio = random.Random(20261223)  # noqa: S311
    concluem = 0
    for _ in range(2000):
        amostra = [sorteio.gauss(0, desvio) for _ in range(n)]
        limite = fmean(amostra) - quantil_t(0.975, n - 1) * stdev(amostra) / math.sqrt(n)
        concluem += limite > -0.25
    # Quatro erros-padrão de 2.000 simulações são 3,6 pontos.
    assert concluem / 2000 == pytest.approx(0.8, abs=0.036)


def test_cenarios_para_concluir_sem_nenhuma_mudanca():
    # 1 - 0,025^(1/35) = 0,1000 e 1 - 0,025^(1/36) = 0,0974: 36 é o primeiro abaixo de 10 pontos.
    parado = intervalo_pareado(cinquenta(0))
    assert cenarios_para_concluir(parado, 0.1) == 36
    assert intervalo_pareado([0.0] * 36).inferior > -0.1
    assert intervalo_pareado([0.0] * 35).inferior <= -0.1


def test_cenarios_para_concluir_com_duas_mudancas_pede_mais_que_os_atuais():
    # Só pelo t bastariam 33; com o limite binomial, 4 em 100 dão 9,9 pontos.
    n = cenarios_para_concluir(intervalo_pareado(cinquenta(2)), 0.1)
    assert n == 100
    assert limite_binomial(4, n)[1] < 0.1 < limite_binomial(4, n - 1)[1]


@pytest.mark.parametrize("margem", [0, -0.1, 1.5, math.nan])
def test_cenarios_para_concluir_recusa_margem_sem_sentido(margem):
    with pytest.raises(ValueError):
        cenarios_para_concluir(intervalo_pareado(cinquenta(2)), margem)
