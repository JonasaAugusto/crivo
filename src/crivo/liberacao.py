"""O que a fala do atendente libera: fatos que o cliente pode contar e o aviso de conclusão.

É a mesma regra para o cliente por LLM e para o verificador, para que os dois nunca discordem.
"""

import re
import unicodedata
from collections.abc import Iterable

from crivo.cenarios import Cenario
from crivo.texto import normalizar

# Fica no lugar de um dado que o cliente ainda não pode conhecer.
MARCA_OCULTO = "[a definir]"
_PALAVRA = re.compile(r"\w+")


def _contem_algum(fala: str, trechos: Iterable[str]) -> bool:
    fala = normalizar(fala)
    # Um trecho só com sinais fica vazio depois de normalizado, e estaria em qualquer fala.
    return any(trecho and trecho in fala for trecho in map(normalizar, trechos))


def fatos_liberados(cenario: Cenario, fala_do_agente: str) -> frozenset[str]:
    """Fatos com regra que esta fala permite contar."""
    return frozenset(
        fato
        for fato, trechos in cenario.revelar_quando.items()
        if _contem_algum(fala_do_agente, trechos)
    )


def avisou_conclusao(cenario: Cenario, fala_do_agente: str) -> bool | None:
    """None se o cenário não diz como o atendente avisa que terminou."""
    if cenario.concluir_quando is None:
        return None
    return _contem_algum(fala_do_agente, cenario.concluir_quando)


def _palavras(texto: str) -> list[tuple[str, int, int]]:
    return [(normalizar(a[0]), *a.span()) for a in _PALAVRA.finditer(texto)]


def ocultar(texto: str, valores: Iterable[str]) -> str:
    """Troca cada valor pela marca, sem ligar para acento, maiúscula ou pontuação.

    O objetivo e a persona costumam citar o dado que `revelar_quando` guarda. Só acha o valor
    inteiro: não pega paráfrase, sinônimo nem um pedaço dele.
    """
    composto = unicodedata.normalize("NFC", texto)
    palavras = _palavras(composto)
    procurados = [[p for p, *_ in _palavras(unicodedata.normalize("NFC", v))] for v in valores]
    trechos, i = [], 0
    while i < len(palavras):
        # O mais longo primeiro: um valor pode ser o começo de outro.
        tamanho = max(
            (len(v) for v in procurados if v and [p for p, *_ in palavras[i : i + len(v)]] == v),
            default=0,
        )
        if tamanho:
            trechos.append((palavras[i][1], palavras[i + tamanho - 1][2]))
        i += tamanho or 1
    if not trechos:
        return texto
    partes, fim_anterior = [], 0
    for inicio, fim in trechos:
        partes += [composto[fim_anterior:inicio], MARCA_OCULTO]
        fim_anterior = fim
    return "".join([*partes, composto[fim_anterior:]])
