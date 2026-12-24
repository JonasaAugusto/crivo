import math
import random

import pytest

from crivo.calibracao import Par, medir


def pares(pp=0, pf=0, fp=0, ff=0, ps=0, fs=0, *, versao="a", prefixo="c", cenario=None):
    """Primeira letra: a pessoa. Segunda: o juiz, com `s` de sem resposta. Um cenário por par."""
    contagens = {
        ("passou", "passou"): pp,
        ("passou", "falhou"): pf,
        ("passou", "sem_resposta"): ps,
        ("falhou", "passou"): fp,
        ("falhou", "falhou"): ff,
        ("falhou", "sem_resposta"): fs,
    }
    respostas = [resposta for resposta, n in contagens.items() for _ in range(n)]
    return [
        Par(cenario or f"{prefixo}{i}", versao, rotulo, juiz)
        for i, (rotulo, juiz) in enumerate(respostas)
    ]


@pytest.mark.parametrize(
    ("matriz", "esperado"),
    [
        # Verbete "Cohen's kappa" da Wikipedia: o primeiro exemplo e os dois que mostram a mesma
        # concordância, de 60%, com kappa diferente.
        ((20, 5, 10, 15), 0.40),
        ((45, 15, 25, 15), 0.1304),
        ((25, 35, 5, 35), 0.2593),
    ],
)
def test_kappa_confere_com_exemplos_publicados(matriz, esperado):
    casas = 1e-9 if esperado == 0.40 else 5e-5  # os outros foram publicados com quatro casas
    assert medir(pares(*matriz)).kappa == pytest.approx(esperado, abs=casas)


def test_sensibilidade_e_especificidade_conferem_com_exemplo_publicado():
    # Altman e Bland, BMJ 1994;308:1552: cintilografia do fígado, 231 de 258 e 54 de 86.
    medida = medir(pares(pp=54, pf=32, fp=27, ff=231))
    assert medida.matriz == {
        "passou": {"passou": 54, "falhou": 32, "sem_resposta": 0},
        "falhou": {"passou": 27, "falhou": 231, "sem_resposta": 0},
    }
    assert (medida.sensibilidade.acertos, medida.sensibilidade.total) == (231, 258)
    assert round(medida.sensibilidade.valor, 2) == 0.90
    assert round(medida.especificidade.valor, 2) == 0.63
    assert medida.concordancia.acertos == 285


def test_limites_das_taxas_sao_os_binomiais_exatos():
    # Clopper-Pearson de 0 em 10 tem forma fechada: 1 - 0,025^(1/10).
    medida = medir(pares(pp=10, fp=10))
    assert medida.sensibilidade.inferior == 0
    assert medida.sensibilidade.superior == pytest.approx(1 - 0.025**0.1, abs=1e-9)
    assert medida.especificidade.inferior == pytest.approx(0.025**0.1, abs=1e-9)


def test_juiz_que_sempre_aprova_nao_engana():
    medida = medir(pares(pp=90, fp=10))
    assert medida.concordancia.valor == 0.90
    assert medida.kappa == 0
    assert medida.sensibilidade.valor == 0
    # Todo sorteio daria kappa zero, e um intervalo sem largura seria certeza inventada.
    assert medida.kappa_intervalo is None


def test_sem_resposta_e_erro_nas_duas_taxas_e_categoria_no_kappa():
    medida = medir(pares(pp=8, ps=2, ff=6, fs=4))
    assert (medida.especificidade.acertos, medida.especificidade.total) == (8, 10)
    assert (medida.sensibilidade.acertos, medida.sensibilidade.total) == (6, 10)
    assert (medida.sem_resposta.acertos, medida.sem_resposta.total) == (6, 20)
    # Concordância 14/20; acaso 0,5 * 8/20 + 0,5 * 6/20 = 0,35; (0,70 - 0,35) / 0,65.
    assert medida.kappa == pytest.approx(0.35 / 0.65, abs=1e-12)


def test_o_que_a_pessoa_nao_avaliou_sai_da_conta():
    lidos = pares(pp=8, pf=2, fp=3, ff=7)
    fora = [Par(f"x{i}", "a", "nao_avaliavel", "falhou") for i in range(5)]
    medida = medir(lidos + fora)
    assert (medida.avaliaveis, medida.fora) == (20, 5)
    assert medida.kappa_intervalo == medir(lidos).kappa_intervalo
    assert medida.sensibilidade == medir(lidos).sensibilidade


@pytest.mark.parametrize("matriz", [{"pp": 30}, {"pp": 20, "pf": 10}, {"ff": 30}, {}])
def test_uma_classe_so_nao_da_kappa(matriz):
    medida = medir(pares(**matriz))
    assert medida.kappa is None
    assert medida.kappa_intervalo is None


def test_taxa_sem_nenhum_caso_e_nula():
    taxa = medir(pares(pp=30)).sensibilidade
    assert (taxa.acertos, taxa.total) == (0, 0)
    assert (taxa.valor, taxa.inferior, taxa.superior) == (None, None, None)


def test_ordem_dos_pares_nao_muda_nada():
    originais = pares(20, 5, 10, 15, 2, 3) + pares(18, 6, 4, 12, 1, 0, versao="b")
    esperado = medir(originais)
    for semente in range(5):
        misturados = originais.copy()
        random.Random(semente).shuffle(misturados)  # noqa: S311
        assert medir(misturados) == esperado


def test_intervalo_do_kappa_confere_com_a_variancia_analitica():
    """Com um par por cenário, o bootstrap chega perto da fórmula para amostras grandes.

    Fleiss, Cohen e Everitt (1969), escrita aqui de outro jeito, sobre proporções.
    """
    matriz = {("p", "p"): 200, ("p", "f"): 50, ("f", "p"): 100, ("f", "f"): 150}
    n = sum(matriz.values())
    p = {celula: valor / n for celula, valor in matriz.items()}
    linha = {x: p[x, "p"] + p[x, "f"] for x in "pf"}
    coluna = {x: p["p", x] + p["f", x] for x in "pf"}
    po = p["p", "p"] + p["f", "f"]
    pe = sum(linha[x] * coluna[x] for x in "pf")
    kappa = (po - pe) / (1 - pe)
    a = sum(p[x, x] * (1 - (linha[x] + coluna[x]) * (1 - kappa)) ** 2 for x in "pf")
    b = (1 - kappa) ** 2 * sum(
        p[i, j] * (coluna[i] + linha[j]) ** 2 for i in "pf" for j in "pf" if i != j
    )
    c = (kappa - pe * (1 - kappa)) ** 2
    erro = math.sqrt((a + b - c) / n) / (1 - pe)

    inferior, superior = medir(pares(200, 50, 100, 150)).kappa_intervalo
    assert inferior == pytest.approx(kappa - 1.96 * erro, abs=0.015)
    assert superior == pytest.approx(kappa + 1.96 * erro, abs=0.015)


def test_o_sorteio_e_de_cenarios_e_nao_de_conversas():
    juntos = [
        Par(par.cenario, versao, par.rotulo, par.juiz)
        for par in pares(20, 5, 10, 15)
        for versao in "ab"
    ]
    separados = [
        Par(f"{par.cenario}{par.versao_agente}", "a", par.rotulo, par.juiz) for par in juntos
    ]

    def largura(lista):
        inferior, superior = medir(lista).kappa_intervalo
        return superior - inferior

    # B repete A: são 50 informações, e não 100.
    assert medir(juntos).kappa_intervalo == medir(pares(20, 5, 10, 15)).kappa_intervalo
    assert largura(juntos) > 1.2 * largura(separados)


def test_concordancia_total_ainda_tem_incerteza():
    inferior, superior = medir(pares(pp=25, ff=25)).kappa_intervalo
    # Nenhum caso em 50: até 1 - 0,025^(1/50) dos cenários; a concordância por acaso é 0,5.
    assert inferior == pytest.approx(1 - (1 - 0.025 ** (1 / 50)) / 0.5, abs=1e-9)
    assert superior == 1


def test_um_cenario_so_ou_poucos_da_mesma_classe_nao_dao_intervalo():
    um = medir(pares(10, 2, 3, 9, cenario="unico"))
    assert um.kappa is not None
    assert um.kappa_intervalo is None
    # Só um cenário reprovado: mais de um terço dos sorteios fica sem ele.
    assert medir(pares(pp=20, pf=5, ff=1)).kappa_intervalo is None


def test_valor_desconhecido_e_recusado():
    with pytest.raises(ValueError, match="Rótulo"):
        medir([Par("c", "a", "aprovado", "passou")])
    with pytest.raises(ValueError, match="juiz"):
        medir([Par("c", "a", "passou", "nao_avaliavel")])
