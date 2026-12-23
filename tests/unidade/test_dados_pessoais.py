"""Só dados fictícios: os números são calculados aqui, a partir de sequências inventadas."""

import pytest

from crivo.dados_pessoais import mascarar_texto


def _digito(valores, maior_peso):
    pesos = [2 + i % (maior_peso - 1) for i in range(len(valores))]
    resto = sum(v * p for v, p in zip(reversed(valores), pesos, strict=True)) % 11
    return 0 if resto < 2 else 11 - resto


def _completar(base, maior_peso):
    for _ in range(2):
        base += str(_digito([ord(c) - 48 for c in base], maior_peso))
    return base


def cpf(base="123123123"):
    return _completar(base, 11)


def formatar(modelo, valor):
    """Troca cada # do modelo por um caractere do valor."""
    caracteres = iter(valor)
    texto = "".join(next(caracteres) if c == "#" else c for c in modelo)
    assert next(caracteres, None) is None
    return texto


# Texto em volta do dado: colado, entre sinais, em outra linha, no meio da frase.
MOLDURAS = ["{}", "é {}.", "({})", "a:{};b", "Dado\n{}\nfim", '"{}"', "ok{}ok", "1) {}, 2 itens"]


def confere(dado, marca, molduras=MOLDURAS):
    for moldura in molduras:
        texto = moldura.format(dado)
        assert mascarar_texto(texto) == moldura.format(marca), repr(texto)


@pytest.mark.parametrize(
    "modelo",
    [
        "###.###.###-##",
        "###########",
        "### ### ### ##",
        "#########-##",
        "######### ##",
        "###-###-###-##",
        "###.###.###/##",
        "###.###.### - ##",
        "###. ###. ###-##",
        "###.###.###\n-##",
        "###.###.\r\n###-##",
        "###.###.###\u2013##",
        "###.###.###\u2011##",
        "###\u00a0###\u00a0###\u00a0##",
        "###\t###\t###\t##",
        "###.###.\u200b###-##",
    ],
)
@pytest.mark.parametrize("base", ["123123123", "000111222", "987000321"])
def test_cpf(modelo, base):
    confere(formatar(modelo, cpf(base)), "[CPF]")


def test_cpf_em_algarismos_largos():
    largo = "".join(chr(0xFF10 + int(c)) for c in cpf())
    confere(largo, "[CPF]")


def test_cpf_que_nao_e_cpf():
    certo = cpf()
    trocado = certo[:-1] + str((int(certo[-1]) + 1) % 10)
    for texto in (
        formatar("###.###.###-##", trocado),
        "111.111.111-11",
        "000.000.000-00",
        certo + "0",
        "0" + certo,
        formatar("###,###,###,##", certo),
    ):
        assert mascarar_texto(texto) == texto


def test_dado_que_comeca_dentro_de_um_numero_recusado():
    texto = f"lote 123 {formatar('###.###.###-##', cpf())}"
    assert mascarar_texto(texto) == "lote 123 [CPF]"
