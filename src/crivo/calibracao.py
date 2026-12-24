"""Quanto o juiz concorda com uma pessoa. Não usa banco nem rede.

"Falhou" é a classe positiva. Sensibilidade: das conversas que a pessoa reprovou, quantas o juiz
reprovou. Especificidade: das que ela aprovou, quantas ele aprovou. Quando o juiz não dá resposta
válida, ele erra nas duas.
"""

import random
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from crivo.contratos import Resultado
from crivo.estatistica import limite_binomial

Origem = Literal["humana", "sintetica"]
RespostaJuiz = Literal["passou", "falhou", "sem_resposta"]

ROTULOS = ("passou", "falhou")
RESPOSTAS = ("passou", "falhou", "sem_resposta")
REAMOSTRAS = 2_000
_SEMENTE = 20261224
_DESCARTE_MAXIMO = 0.05
# Seis contagens em um inteiro só: somar cenários vira uma soma de inteiros.
_BITS = 32
_MASCARA = (1 << _BITS) - 1

# Contagens na ordem da matriz: a linha da pessoa que aprovou e, depois, a da que reprovou.
Contagens = tuple[int, int, int, int, int, int]


@dataclass(frozen=True)
class Par:
    """O que a pessoa e o juiz disseram da mesma conversa."""

    cenario: str
    versao_agente: str
    rotulo: Resultado
    juiz: RespostaJuiz


@dataclass(frozen=True)
class Taxa:
    """Sem nenhum caso, a taxa e os limites são nulos, e não zero."""

    acertos: int
    total: int
    valor: float | None
    inferior: float | None
    superior: float | None


@dataclass(frozen=True)
class Medida:
    matriz: dict[str, dict[str, int]]  # rótulo da pessoa -> resposta do juiz -> conversas
    avaliaveis: int
    fora: int  # a pessoa disse que não dá para avaliar
    kappa: float | None
    kappa_intervalo: tuple[float, float] | None
    sensibilidade: Taxa
    especificidade: Taxa
    concordancia: Taxa
    sem_resposta: Taxa
    # Uma linha por cenário, sem o nome. É o que permite refazer o intervalo do kappa.
    por_cenario: tuple[Contagens, ...]


def medir(pares: Sequence[Par]) -> Medida:
    """A ordem dos pares não muda nenhum número."""
    cenarios: dict[str, list[int]] = defaultdict(lambda: [0] * 6)
    fora = 0
    for par in pares:
        if par.juiz not in RESPOSTAS:
            raise ValueError(f"Resposta do juiz desconhecida: {par.juiz!r}")
        if par.rotulo == "nao_avaliavel":
            fora += 1
        elif par.rotulo in ROTULOS:
            posicao = ROTULOS.index(par.rotulo) * 3 + RESPOSTAS.index(par.juiz)
            cenarios[par.cenario][posicao] += 1
        else:
            raise ValueError(f"Rótulo desconhecido: {par.rotulo!r}")
    return _medir_contagens([tuple(c) for c in cenarios.values()], fora)


def _medir_contagens(cenarios: Iterable[Contagens], fora: int) -> Medida:
    por_cenario = tuple(sorted(cenarios))
    total: Contagens = tuple(map(sum, zip(*por_cenario, strict=True))) or (0,) * 6
    aprovou, reprovou = total[:3], total[3:]
    n = sum(total)
    return Medida(
        matriz={
            rotulo: dict(zip(RESPOSTAS, linha, strict=True))
            for rotulo, linha in zip(ROTULOS, (aprovou, reprovou), strict=True)
        },
        avaliaveis=n,
        fora=fora,
        kappa=_kappa(*total),
        kappa_intervalo=_intervalo_kappa(por_cenario, total),
        sensibilidade=_taxa(reprovou[1], sum(reprovou)),
        especificidade=_taxa(aprovou[0], sum(aprovou)),
        concordancia=_taxa(aprovou[0] + reprovou[1], n),
        sem_resposta=_taxa(aprovou[2] + reprovou[2], n),
        por_cenario=por_cenario,
    )


def _taxa(acertos: int, total: int) -> Taxa:
    if total == 0:
        return Taxa(0, 0, None, None, None)
    return Taxa(acertos, total, acertos / total, *limite_binomial(acertos, total))


def _kappa(pp: int, pf: int, ps: int, fp: int, ff: int, fs: int) -> float | None:
    """Kappa de Cohen (1960), com "sem resposta" como categoria que só o juiz usa.

    Nulo se a pessoa só usou uma das classes: não há como separar acerto de acaso.
    """
    aprovou, reprovou = pp + pf + ps, fp + ff + fs
    if not aprovou or not reprovou:
        return None
    n = aprovou + reprovou
    # Tudo vezes n ao quadrado: a conta é de inteiros até a divisão.
    acaso = aprovou * (pp + fp) + reprovou * (pf + ff)
    return (n * (pp + ff) - acaso) / (n * n - acaso)


def _intervalo_kappa(
    por_cenario: Sequence[Contagens], total: Contagens
) -> tuple[float, float] | None:
    """Intervalo de 95% por bootstrap de percentis, sorteando cenários inteiros.

    A e B do mesmo cenário não são independentes; sortear conversas estreitaria o intervalo.
    """
    kappa = _kappa(*total)
    if kappa is None or len(por_cenario) < 2:
        return None
    codigos = [sum(c << (_BITS * i) for i, c in enumerate(linha)) for linha in por_cenario]
    # Reprodutibilidade, não segurança.
    sorteio = random.Random(_SEMENTE)  # noqa: S311
    valores = []
    for _ in range(REAMOSTRAS):
        soma = sum(sorteio.choices(codigos, k=len(codigos)))
        valor = _kappa(*[(soma >> (_BITS * i)) & _MASCARA for i in range(6)])
        if valor is not None:
            valores.append(valor)
    if REAMOSTRAS - len(valores) > _DESCARTE_MAXIMO * REAMOSTRAS:
        return None
    valores.sort()
    corte = int(0.025 * len(valores))
    inferior, superior = valores[corte], valores[-1 - corte]
    if inferior < superior:
        return inferior, superior
    # Sem variação no sorteio, a largura zero seria certeza inventada.
    if kappa < 1:
        return None
    # Nenhuma discordância: até `fora` dos cenários, o limite binomial de nenhum caso, poderiam
    # discordar. Aproximação, com a concordância por acaso observada.
    pp, _, _, _, ff, _ = total
    fora = limite_binomial(0, len(por_cenario))[1]
    return 1 - fora * (pp + ff) ** 2 / (2 * pp * ff), 1.0
