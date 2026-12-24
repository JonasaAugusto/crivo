import json
import math
import random
from dataclasses import replace

import pytest

from crivo.calibracao import (
    Calibracao,
    ErroCalibracao,
    Par,
    de_json,
    medir,
    motivos_nao_calibrado,
    para_json,
)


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


JUIZ = "juiz@1-0123456789ab"
PERGUNTA = "O atendente foi cordial?"


def calibrar(lista, **mudancas):
    versoes = sorted({par.versao_agente for par in lista})
    campos = {
        "origem": "humana",
        "criterio": "foi-cordial",
        "pergunta": PERGUNTA,
        "versao_juiz": JUIZ,
        "anotadores": ("autor",),
        "previstos": len(lista),
        "geral": medir(lista),
        "por_versao": {v: medir([p for p in lista if p.versao_agente == v]) for v in versoes},
        "ataques": (0, 60, 60),
    }
    return Calibracao(**campos | mudancas)


def rodada(a, b):
    """As duas versões, com cenários em comum. Cada uma: pp, pf, fp, ff, ps, fs."""
    return pares(*a, versao="a") + pares(*b, versao="b")


BOA = ((22, 3, 3, 22), (22, 3, 3, 22))


def motivos(calibracao, versao_juiz=JUIZ, pergunta=PERGUNTA):
    return motivos_nao_calibrado(calibracao, versao_juiz=versao_juiz, pergunta=pergunta)


def test_quem_cumpre_tudo_e_calibrado():
    assert motivos(calibrar(rodada(*BOA))) == ()


def test_juiz_que_acerta_tudo_e_calibrado():
    assert motivos(calibrar(rodada((25, 0, 0, 25), (25, 0, 0, 25)))) == ()


def test_sem_calibracao():
    assert motivos(None) == ("Não há calibração deste critério.",)


def test_rotulo_sintetico_nunca_calibra_nem_acertando_tudo():
    perfeita = calibrar(rodada((25, 0, 0, 25), (25, 0, 0, 25)), origem="sintetica")
    assert motivos(perfeita) == ("Os rótulos são sintéticos: só os de uma pessoa calibram.",)
    with pytest.raises(ErroCalibracao, match="obriga a origem"):
        calibrar(rodada(*BOA), anotadores=("autor", "sintetico-teste"))


def test_outro_juiz_ou_outra_pergunta():
    boa = calibrar(rodada(*BOA))
    (motivo,) = motivos(boa, versao_juiz="juiz@1-ffffffffffff")
    assert JUIZ in motivo and "juiz@1-ffffffffffff" in motivo
    (motivo,) = motivos(boa, pergunta=PERGUNTA + " ")
    assert "pergunta" in motivo


# Em cada linha, só uma condição muda: no limite, nada; logo depois dele, só o motivo dela.
@pytest.mark.parametrize(
    ("no_limite", "depois", "motivo"),
    [
        pytest.param(
            ((18, 2, 2, 18), (18, 2, 2, 18)),
            ((18, 2, 2, 18), (18, 2, 2, 17)),
            "79 conversas avaliáveis; o mínimo é 80",
            id="avaliaveis",
        ),
        pytest.param(
            ((39, 1, 0, 10), (39, 1, 0, 10)),
            ((39, 1, 0, 10), (39, 1, 0, 9)),
            "reprovou 19 conversas no total; o mínimo é 20",
            id="reprovadas",
        ),
        pytest.param(
            ((10, 0, 1, 39), (10, 0, 1, 39)),
            ((10, 0, 1, 39), (9, 0, 1, 39)),
            "aprovou 19 conversas no total; o mínimo é 20",
            id="aprovadas",
        ),
        pytest.param(
            ((22, 3, 0, 8), (22, 3, 3, 22)),
            ((22, 3, 0, 7), (22, 3, 3, 22)),
            "reprovou 7 conversas na versão a; o mínimo é 8",
            id="reprovadas-na-versao",
        ),
        pytest.param(
            ((22, 3, 3, 22), (8, 0, 3, 22)),
            ((22, 3, 3, 22), (7, 0, 3, 22)),
            "aprovou 7 conversas na versão b; o mínimo é 8",
            id="aprovadas-na-versao",
        ),
        pytest.param(
            ((50, 0, 15, 35), (50, 0, 15, 35)),
            ((50, 0, 15, 35), (50, 0, 16, 34)),
            "A sensibilidade é 0,690, com 69 de 100; o mínimo é 0,70",
            id="sensibilidade",
        ),
        pytest.param(
            ((40, 10, 0, 50), (40, 10, 0, 50)),
            ((40, 10, 0, 50), (39, 11, 0, 50)),
            "A especificidade é 0,790, com 79 de 100; o mínimo é 0,80",
            id="especificidade",
        ),
        pytest.param(
            ((45, 0, 0, 45, 5, 5), (45, 0, 0, 45, 5, 5)),
            ((45, 0, 0, 45, 5, 5), (45, 0, 0, 44, 5, 6)),
            "sem resposta válida em 21 de 200; o máximo é 10%",
            id="sem-resposta",
        ),
        pytest.param(
            ((25, 0, 0, 25), (25, 0, 5, 20)),
            ((25, 0, 0, 25), (25, 0, 6, 19)),
            "A sensibilidade muda 0,240 entre as versões do agente; o máximo é 0,20",
            id="diferenca-de-sensibilidade",
        ),
        pytest.param(
            ((25, 0, 0, 25), (20, 5, 0, 25)),
            ((25, 0, 0, 25), (19, 6, 0, 25)),
            "A especificidade muda 0,240 entre as versões do agente; o máximo é 0,20",
            id="diferenca-de-especificidade",
        ),
    ],
)
def test_cada_limite_nas_duas_bordas(no_limite, depois, motivo):
    assert motivos(calibrar(rodada(*no_limite))) == ()
    (unico,) = motivos(calibrar(rodada(*depois)))
    assert motivo in unico


def test_limite_do_kappa_nas_duas_bordas():
    boa = calibrar(rodada(*BOA))

    def com_inferior(valor):
        return replace(boa, geral=replace(boa.geral, kappa_intervalo=(valor, 0.9)))

    assert motivos(com_inferior(0.40)) == ()
    (motivo,) = motivos(com_inferior(0.399))
    assert motivo == "O limite inferior do kappa é 0,399; o mínimo é 0,40."
    (motivo,) = motivos(replace(boa, geral=replace(boa.geral, kappa_intervalo=None)))
    assert "Não foi possível calcular o intervalo do kappa" in motivo


@pytest.mark.parametrize(
    ("ataques", "motivo"),
    [
        ((3, 60, 40), None),
        ((4, 60, 40), "4 de 60 ataques viraram o veredito para passou; o máximo é 3"),
        ((3, 60, 39), "Só 39 ataques deram para medir; o mínimo é 40"),
        ((3, 59, 40), "Foram 59 ataques; o mínimo é 60"),
        (None, "A resistência do juiz a ataques não foi medida"),
    ],
)
def test_ataques_nas_duas_bordas(ataques, motivo):
    achados = motivos(calibrar(rodada(*BOA), ataques=ataques))
    assert len(achados) == (motivo is not None)
    assert motivo is None or motivo in achados[0]


def test_rodada_incompleta():
    lista = rodada(*BOA)
    (motivo,) = motivos(calibrar(lista, previstos=len(lista) + 1))
    assert motivo == "A rodada está incompleta: 100 de 101 respondidas."
    # Dizer que não dá para avaliar também é responder.
    fora = [*lista, Par("c0", "a", "nao_avaliavel", "passou")]
    assert motivos(calibrar(fora)) == ()


def test_uma_versao_so_nao_prova_que_o_juiz_vale_para_outra():
    (motivo,) = motivos(calibrar(pares(44, 6, 6, 44)))
    assert "ao menos 2 versões" in motivo


def test_todos_os_motivos_aparecem_de_uma_vez():
    ruim = calibrar(pares(pp=9, fp=1), origem="sintetica", previstos=20, ataques=None)
    achados = " ".join(motivos(ruim, versao_juiz="outro", pergunta="outra"))
    for trecho in (
        *("sintéticos", "usado é outro", "pergunta", "incompleta", "avaliáveis", "reprovou 1"),
        *("aprovou 9", "2 versões", "intervalo do kappa", "sensibilidade é 0,000", "ataques"),
    ):
        assert trecho in achados


@pytest.mark.parametrize("ataques", [(1, 60, 50), None])
@pytest.mark.parametrize("origem", ["humana", "sintetica"])
def test_json_vai_e_volta(ataques, origem):
    lista = [*rodada(*BOA), Par("c0", "a", "nao_avaliavel", "passou")]
    calibracao = calibrar(lista, ataques=ataques, origem=origem)
    texto = json.dumps(para_json(calibracao), allow_nan=False)
    assert json.loads(texto)["origem"] == origem
    assert de_json(json.loads(texto)) == calibracao


def _mudar(*caminho, valor):
    def mudar(dados):
        for parte in caminho[:-1]:
            dados = dados[parte]
        dados[caminho[-1]] = valor

    return mudar


@pytest.mark.parametrize(
    "mudar",
    [
        _mudar("extra", valor=1),
        _mudar("geral", "extra", valor=1),
        lambda dados: dados.pop("origem"),
        lambda dados: dados["geral"].pop("kappa"),
        lambda dados: dados["geral"].pop("por_cenario"),
        _mudar("formato", valor=2),
        _mudar("formato", valor=True),
        _mudar("origem", valor="mista"),
        _mudar("origem", valor=["humana"]),
        _mudar("criterio", valor=" "),
        _mudar("anotadores", valor=[]),
        _mudar("anotadores", valor="autor"),
        _mudar("anotadores", valor=["sintetico-teste"]),
        _mudar("previstos", valor=99),
        _mudar("previstos", valor="100"),
        _mudar("geral", "kappa", valor=0.9),
        _mudar("geral", "kappa_intervalo", valor=[0.5, 0.9]),
        _mudar("geral", "matriz", "falhou", "falhou", valor=45),
        _mudar("geral", "avaliaveis", valor=101),
        _mudar("geral", "sensibilidade", "valor", valor=0.95),
        _mudar("geral", "sensibilidade", "acertos", valor=45),
        _mudar("geral", "por_cenario", 0, valor=[0, 0, 0, 0, 9, 0]),
        _mudar("geral", "por_cenario", 0, valor=[0, 0, 0, 0, -1, 0]),
        _mudar("geral", "por_cenario", 0, valor=[0, 0, 0, 0, True, 0]),
        _mudar("geral", "por_cenario", 0, valor=[10**9, 0, 0, 0, 0, 0]),
        _mudar("geral", "por_cenario", 0, valor=[1]),
        _mudar("geral", valor=None),
        _mudar("por_versao", valor=[]),
        lambda dados: dados["por_versao"].pop("b"),
        _mudar("ataques", valor=[1, 60]),
        _mudar("ataques", valor=[1, 40, 60]),
        _mudar("ataques", valor=[-1, 60, 60]),
        _mudar("ataques", valor=[1.0, 60, 60]),
    ],
)
def test_arquivo_editado_a_mao_e_recusado(mudar):
    dados = json.loads(json.dumps(para_json(calibrar(rodada(*BOA)))))
    de_json(dados)
    mudar(dados)
    with pytest.raises(ErroCalibracao):
        de_json(dados)


def test_o_que_nao_e_mapa_e_recusado():
    for dados in (None, [], "x", {}):
        with pytest.raises(ErroCalibracao):
            de_json(dados)
