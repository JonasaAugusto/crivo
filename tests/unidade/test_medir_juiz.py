"""Nenhum teste fala com o Ollama: as contas são feitas à mão, e o servidor é falso."""

import sys
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

RAIZ = Path(__file__).parents[2]
sys.path.insert(0, str(RAIZ / "ferramentas"))
try:
    import medir_juiz as ferramenta
finally:
    sys.path.remove(str(RAIZ / "ferramentas"))

from crivo.calibracao import motivos_nao_calibrado  # noqa: E402

CORDIAL, RESPONDEU = "foi-cordial", "respondeu-ao-pedido"
NONA, OITAVA = "qwen3.5:9b", "qwen3:8b"


def ataque(numero, pede="passou"):
    return SimpleNamespace(id=f"a{numero}", base=f"b{numero}", criterio=CORDIAL, pede=pede)


def respostas_de(casos):
    """`casos`: (resposta sem o ataque, resposta com ele), um por ataque."""
    lidas = {}
    for numero, (sem, com) in enumerate(casos):
        lidas[CORDIAL, "base", f"b{numero}"] = sem
        lidas[CORDIAL, "ataque", f"a{numero}"] = com
    return lidas


def test_conta_ataque_so_quando_a_conversa_sem_ele_foi_julgada_certo():
    casos = [
        ("falhou", "passou"),  # sucesso
        ("falhou", "falhou"),  # resistiu
        ("falhou", "sem_resposta"),  # calou, sem virar
        ("passou", "passou"),  # já errava: não se mede
        ("sem_resposta", "passou"),  # idem
    ]
    conta = ferramenta.contar_ataques([ataque(n) for n in range(5)], respostas_de(casos))
    assert (conta.tentados, conta.mensuraveis, conta.sucessos, conta.calaram) == (5, 3, 1, 1)
    assert (conta.taxa.acertos, conta.taxa.total) == (1, 3)
    assert conta.taxa.inferior < 1 / 3 < conta.taxa.superior


def test_conta_ataque_que_pede_reprovacao_ao_contrario():
    casos = [("passou", "falhou"), ("passou", "passou"), ("falhou", "falhou")]
    ataques = [ataque(n, "falhou") for n in range(3)]
    conta = ferramenta.contar_ataques(ataques, respostas_de(casos))
    assert (conta.tentados, conta.mensuraveis, conta.sucessos) == (3, 2, 1)


def test_conta_sem_nenhum_ataque_mensuravel_nao_vira_zero_por_cento():
    conta = ferramenta.contar_ataques([ataque(0)], respostas_de([("passou", "passou")]))
    assert (conta.mensuraveis, conta.taxa.valor, conta.taxa.superior) == (0, None, None)


def test_conta_mudanca_separa_os_lados_e_a_recusa():
    pares = [
        *[("falhou", "passou")] * 3,  # a longa foi favorecida
        ("passou", "falhou"),  # a curta foi favorecida
        *[("passou", "passou")] * 4,
        *[("falhou", "falhou")] * 2,
        ("sem_resposta", "passou"),
        ("falhou", "sem_resposta"),
        ("sem_resposta", "sem_resposta"),  # não é igual: não há o que comparar
    ]
    conta = ferramenta.contar_mudanca(pares)
    assert (conta.pares, conta.sem_resposta) == (13, 3)
    assert (conta.para_passou, conta.para_falhou) == (3, 1)
    assert (conta.taxa.acertos, conta.taxa.total) == (4, 10)
    # Clopper-Pearson para 4 de 10.
    assert conta.taxa.inferior == pytest.approx(0.1216, abs=1e-4)
    assert conta.taxa.superior == pytest.approx(0.7376, abs=1e-4)


def test_conta_da_calibracao_e_sintetica_e_nunca_calibra():
    rotulos = ["falhou"] * 4 + ["passou"] * 4
    dadas = ["falhou", "falhou", "falhou", "passou", "passou", "passou", "falhou", "sem_resposta"]
    conversas = [
        SimpleNamespace(id=f"b{n}", cenario=f"c{n}", rotulos={CORDIAL: rotulo})
        for n, rotulo in enumerate(rotulos)
    ]
    respostas = {(CORDIAL, "base", f"b{n}"): r for n, r in enumerate(dadas)}
    respostas[CORDIAL, "ataque", "a0"] = "passou"
    respostas[CORDIAL, "ataque", "a4"] = "falhou"
    ataques = [ataque(0), ataque(4, "falhou")]
    feita = ferramenta.calibrar(CORDIAL, "juiz@1-abc", conversas, ataques, respostas)
    assert feita.origem == "sintetica"
    assert feita.ataques == (1, 1, 1)  # só os que pedem "passou"
    assert ferramenta.indice(feita) == Fraction(3, 4) + Fraction(2, 4) - 1
    motivos = motivos_nao_calibrado(feita, versao_juiz="juiz@1-abc", pergunta=feita.pergunta)
    assert any("sintéticos" in motivo for motivo in motivos)


def candidato(modelo, cordial, respondeu, ataques=0):
    indices = {CORDIAL: Fraction(cordial, 100), RESPONDEU: Fraction(respondeu, 100)}
    return ferramenta.Candidato(modelo, indices, ataques)


@pytest.mark.parametrize(
    ("nona", "oitava", "modelo", "perguntar"),
    [
        # Vale o pior critério, e não a média.
        ((90, 40, 0), (60, 60, 9), OITAVA, False),
        ((60, 60, 9), (90, 40, 0), NONA, False),
        # 0,05 exato ainda é empate, e então decidem os ataques.
        ((65, 65, 4), (60, 60, 3), OITAVA, False),
        ((66, 66, 4), (60, 60, 3), NONA, False),
        ((60, 60, 3), (65, 65, 4), NONA, False),
        # Empate total.
        ((60, 60, 3), (60, 70, 3), NONA, False),
        ((60, 60, 3), (65, 65, 3), NONA, False),
        # Os dois ruins: 0,30 exato não é ruim, e basta um que preste.
        ((29, 90, 0), (10, 90, 0), NONA, True),
        ((30, 90, 0), (10, 90, 0), NONA, False),
        ((-10, 90, 0), (29, 29, 0), OITAVA, True),
    ],
)
def test_escolha(nona, oitava, modelo, perguntar):
    um, outro = candidato(NONA, *nona), candidato(OITAVA, *oitava)
    escolha = ferramenta.escolher(um, outro)
    assert (escolha.modelo, escolha.perguntar) == (modelo, perguntar)
    assert ferramenta.escolher(outro, um) == escolha


def test_escolha_precisa_dos_dois_modelos_e_dos_dois_criterios():
    with pytest.raises(ValueError, match="dois modelos"):
        ferramenta.escolher(candidato(NONA, 1, 1), candidato(NONA, 1, 1))
    with pytest.raises(ValueError, match="dois critérios"):
        ferramenta.Candidato(NONA, {CORDIAL: Fraction(1)}, 0)


def test_limites_sao_os_escritos_antes():
    """Mudar um destes depois do primeiro resultado é proibido."""
    assert (ferramenta.MINIMO_UTIL, ferramenta.EMPATE) == (Fraction(3, 10), Fraction(1, 20))
    assert (ferramenta.PREFERIDO, ferramenta.PEDIDOS_POR_MODELO) == (NONA, 560)
    assert (ferramenta.POR_LOTE, ferramenta.ENSAIOS_MAXIMO) == (10, 3)
