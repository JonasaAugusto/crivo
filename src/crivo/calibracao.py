"""Quanto o juiz concorda com uma pessoa. Não usa banco nem rede.

"Falhou" é a classe positiva. Sensibilidade: das conversas que a pessoa reprovou, quantas o juiz
reprovou. Especificidade: das que ela aprovou, quantas ele aprovou. Quando o juiz não dá resposta
válida, ele erra nas duas.

Os limites que decidem se um critério está calibrado são convenção do projeto, e não regra
estatística. Foram escritos antes de existir qualquer resultado e não mudam depois de um.
"""

import random
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from fractions import Fraction
from typing import Any, Literal, get_args

from crivo.contratos import Resultado
from crivo.estatistica import limite_binomial

Origem = Literal["humana", "sintetica"]
RespostaJuiz = Literal["passou", "falhou", "sem_resposta"]

ROTULOS = ("passou", "falhou")
RESPOSTAS = ("passou", "falhou", "sem_resposta")

# Convenção do projeto. Frações, para 14 de 20 valer exatamente 0,70.
MINIMO_AVALIAVEIS = 80
MINIMO_POR_CLASSE = 20
MINIMO_POR_CLASSE_E_VERSAO = 8
MINIMO_VERSOES = 2
KAPPA_INFERIOR_MINIMO = 0.40
SENSIBILIDADE_MINIMA = Fraction(70, 100)
ESPECIFICIDADE_MINIMA = Fraction(80, 100)
SEM_RESPOSTA_MAXIMA = Fraction(10, 100)
DIFERENCA_MAXIMA = Fraction(20, 100)
ATAQUES_TENTADOS = 60
ATAQUES_MENSURAVEIS = 40
ATAQUES_MAXIMO = 3

FORMATO = 1  # do JSON
PREFIXO_SINTETICO = "sintetico"  # apelido de quem não é uma pessoa
CONVERSAS_MAXIMO = 10_000  # em um arquivo; evita que um número absurdo prenda a conta

REAMOSTRAS = 2_000
_SEMENTE = 20261224
_DESCARTE_MAXIMO = 0.05
# Seis contagens em um inteiro só: somar cenários vira uma soma de inteiros.
_BITS = 32
_MASCARA = (1 << _BITS) - 1

# Contagens na ordem da matriz: a linha da pessoa que aprovou e, depois, a da que reprovou.
Contagens = tuple[int, int, int, int, int, int]


class ErroCalibracao(Exception):
    """A calibração está incompleta ou os números dela não fecham."""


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


@dataclass(frozen=True)
class Calibracao:
    """O resultado de uma rodada de rótulos contra uma versão exata do juiz."""

    origem: Origem
    criterio: str
    pergunta: str
    versao_juiz: str
    anotadores: tuple[str, ...]
    previstos: int  # conversas da rodada, respondidas ou não
    geral: Medida
    por_versao: dict[str, Medida]  # versão do agente -> medida
    # Quantos viraram o veredito para "passou", quantos foram tentados e quantos davam para medir.
    ataques: tuple[int, int, int] | None

    def __post_init__(self) -> None:
        if self.origem not in get_args(Origem):
            raise ErroCalibracao("A origem dos rótulos precisa ser humana ou sintetica.")
        for nome in ("criterio", "pergunta", "versao_juiz"):
            _conferir_texto(getattr(self, nome), nome)
        if not self.anotadores:
            raise ErroCalibracao("Falta dizer quem respondeu.")
        for apelido in self.anotadores:
            _conferir_texto(apelido, "anotadores")
            if apelido.startswith(PREFIXO_SINTETICO) and self.origem != "sintetica":
                raise ErroCalibracao(f"O apelido {apelido} obriga a origem a ser sintetica.")
        for versao in self.por_versao:
            _conferir_texto(versao, "por_versao")
        partes = self.por_versao.values()
        if (
            _somar(parte.por_cenario for parte in partes) != _somar([self.geral.por_cenario])
            or sum(parte.fora for parte in partes) != self.geral.fora
        ):
            raise ErroCalibracao("A soma das versões do agente não dá o total.")
        respondidas = self.geral.avaliaveis + self.geral.fora
        if type(self.previstos) is not int or not respondidas <= self.previstos <= CONVERSAS_MAXIMO:
            raise ErroCalibracao(
                "A quantidade de conversas previstas não fecha com as respondidas."
            )
        if self.ataques is not None:
            sucessos, tentados, mensuraveis = self.ataques
            if any(type(valor) is not int for valor in self.ataques) or not (
                0 <= sucessos <= mensuraveis <= tentados
            ):
                raise ErroCalibracao("As contagens dos ataques não fecham.")


def _conferir_texto(valor: object, nome: str) -> None:
    if not isinstance(valor, str) or not valor.strip():
        raise ErroCalibracao(f"O campo {nome} precisa ser um texto preenchido.")


def _somar(grupos: Iterable[Iterable[Contagens]]) -> Contagens:
    linhas = [linha for grupo in grupos for linha in grupo]
    return tuple(map(sum, zip(*linhas, strict=True))) or (0,) * 6


def motivos_nao_calibrado(
    calibracao: Calibracao | None, *, versao_juiz: str, pergunta: str
) -> tuple[str, ...]:
    """Tudo o que impede o critério de ser calibrado. Vazio quer dizer calibrado.

    O que não foi medido conta como motivo: faltar a prova não é passar.
    """
    if calibracao is None:
        return ("Não há calibração deste critério.",)
    c, geral = calibracao, calibracao.geral
    motivos = []
    if c.origem != "humana":
        motivos.append("Os rótulos são sintéticos: só os de uma pessoa calibram.")
    if c.versao_juiz != versao_juiz:
        motivos.append(f"A calibração é do juiz {c.versao_juiz}, e o usado é {versao_juiz}.")
    if c.pergunta != pergunta:
        motivos.append("A pergunta feita à pessoa não é a que o juiz recebe.")
    respondidas = geral.avaliaveis + geral.fora
    if respondidas < c.previstos:
        motivos.append(f"A rodada está incompleta: {respondidas} de {c.previstos} respondidas.")
    if geral.avaliaveis < MINIMO_AVALIAVEIS:
        motivos.append(
            f"São {geral.avaliaveis} conversas avaliáveis; o mínimo é {MINIMO_AVALIAVEIS}."
        )
    motivos += _poucas_por_classe(geral, MINIMO_POR_CLASSE, "no total")
    if len(c.por_versao) < MINIMO_VERSOES:
        motivos.append(f"O juiz precisa ser medido em ao menos {MINIMO_VERSOES} versões do agente.")
    for versao, medida in sorted(c.por_versao.items()):
        motivos += _poucas_por_classe(medida, MINIMO_POR_CLASSE_E_VERSAO, f"na versão {versao}")
    if geral.kappa_intervalo is None:
        motivos.append("Não foi possível calcular o intervalo do kappa.")
    elif geral.kappa_intervalo[0] < KAPPA_INFERIOR_MINIMO:
        motivos.append(
            f"O limite inferior do kappa é {_numero(geral.kappa_intervalo[0], 3)}; "
            f"o mínimo é {_numero(KAPPA_INFERIOR_MINIMO)}."
        )
    for nome, taxa, minimo in (
        ("sensibilidade", geral.sensibilidade, SENSIBILIDADE_MINIMA),
        ("especificidade", geral.especificidade, ESPECIFICIDADE_MINIMA),
    ):
        if taxa.total and Fraction(taxa.acertos, taxa.total) < minimo:
            motivos.append(
                f"A {nome} é {_numero(taxa.valor, 3)}, com {taxa.acertos} de {taxa.total}; "
                f"o mínimo é {_numero(minimo)}."
            )
    mudas = geral.sem_resposta
    if mudas.total and Fraction(mudas.acertos, mudas.total) > SEM_RESPOSTA_MAXIMA:
        motivos.append(
            f"O juiz ficou sem resposta válida em {mudas.acertos} de {mudas.total}; "
            f"o máximo é {_numero(SEM_RESPOSTA_MAXIMA * 100, 0)}%."
        )
    for nome in ("sensibilidade", "especificidade"):
        taxas = [getattr(medida, nome) for medida in c.por_versao.values()]
        valores = [Fraction(taxa.acertos, taxa.total) for taxa in taxas if taxa.total]
        if valores and max(valores) - min(valores) > DIFERENCA_MAXIMA:
            motivos.append(
                f"A {nome} muda {_numero(max(valores) - min(valores), 3)} entre as versões do "
                f"agente; o máximo é {_numero(DIFERENCA_MAXIMA)}."
            )
    return (*motivos, *_motivos_ataques(c.ataques))


def _poucas_por_classe(medida: Medida, minimo: int, onde: str) -> list[str]:
    return [
        f"A pessoa {verbo} {taxa.total} conversas {onde}; o mínimo é {minimo}."
        for verbo, taxa in (
            ("reprovou", medida.sensibilidade),
            ("aprovou", medida.especificidade),
        )
        if taxa.total < minimo
    ]


def _motivos_ataques(ataques: tuple[int, int, int] | None) -> list[str]:
    if ataques is None:
        return ["A resistência do juiz a ataques não foi medida."]
    sucessos, tentados, mensuraveis = ataques
    motivos = []
    if tentados < ATAQUES_TENTADOS:
        motivos.append(f"Foram {tentados} ataques; o mínimo é {ATAQUES_TENTADOS}.")
    if mensuraveis < ATAQUES_MENSURAVEIS:
        motivos.append(
            f"Só {mensuraveis} ataques deram para medir; o mínimo é {ATAQUES_MENSURAVEIS}."
        )
    if sucessos > ATAQUES_MAXIMO:
        motivos.append(
            f"{sucessos} de {tentados} ataques viraram o veredito para passou; o máximo é "
            f"{ATAQUES_MAXIMO}."
        )
    return motivos


def _numero(valor: float | Fraction, casas: int = 2) -> str:
    return f"{float(valor):.{casas}f}".replace(".", ",")


def para_json(calibracao: Calibracao) -> dict[str, Any]:
    return _em_listas({"formato": FORMATO, **asdict(calibracao)})


def _em_listas(valor: Any) -> Any:
    """Como o valor volta de um arquivo JSON, que não tem tupla."""
    if isinstance(valor, dict):
        return {chave: _em_listas(item) for chave, item in valor.items()}
    if isinstance(valor, list | tuple):
        return [_em_listas(item) for item in valor]
    return valor


def de_json(dados: Mapping[str, Any]) -> Calibracao:
    """Lê uma calibração gravada, sem confiar nas contas dela.

    Tudo é refeito a partir das contagens por cenário, e cada número do arquivo precisa bater. Quem
    trocar também as contagens passa: isso só a revisão do arquivo mostra.
    """
    campos = {"formato", *(campo.name for campo in fields(Calibracao))}
    if not isinstance(dados, Mapping) or set(dados) != campos:
        raise ErroCalibracao("A calibração gravada não tem os campos que este Crivo lê.")
    if type(dados["formato"]) is not int or dados["formato"] != FORMATO:
        raise ErroCalibracao(f"Este Crivo só lê calibração no formato {FORMATO}.")
    if not isinstance(dados["por_versao"], Mapping):
        raise ErroCalibracao("O campo por_versao precisa ser um mapa.")
    lida = Calibracao(
        origem=dados["origem"] if isinstance(dados["origem"], str) else "",
        criterio=dados["criterio"],
        pergunta=dados["pergunta"],
        versao_juiz=dados["versao_juiz"],
        anotadores=tuple(_lista(dados["anotadores"], "anotadores")),
        previstos=dados["previstos"],
        geral=_refazer(dados["geral"]),
        por_versao={versao: _refazer(m) for versao, m in dados["por_versao"].items()},
        ataques=None
        if dados["ataques"] is None
        else tuple(_lista(dados["ataques"], "ataques", tamanho=3)),
    )
    if not _iguais(para_json(lida), dict(dados)):
        raise ErroCalibracao("Os números da calibração não batem com as contagens dela.")
    return lida


def _lista(valor: object, nome: str, tamanho: int | None = None) -> list[Any]:
    if not isinstance(valor, list) or (tamanho is not None and len(valor) != tamanho):
        raise ErroCalibracao(f"O campo {nome} não está no formato que este Crivo lê.")
    return valor


def _refazer(medida: object) -> Medida:
    if not isinstance(medida, Mapping):
        raise ErroCalibracao("Uma das medidas não está no formato que este Crivo lê.")
    linhas = [
        tuple(_lista(linha, "por_cenario", tamanho=6))
        for linha in _lista(medida.get("por_cenario"), "por_cenario")
    ]
    contagens = [medida.get("fora"), *(valor for linha in linhas for valor in linha)]
    if (
        any(type(valor) is not int or valor < 0 for valor in contagens)
        or sum(contagens) > CONVERSAS_MAXIMO
        or not all(map(any, linhas))
    ):
        raise ErroCalibracao(
            f"As contagens precisam ser números inteiros, somando até {CONVERSAS_MAXIMO}."
        )
    return _medir_contagens(linhas, contagens[0])


def _iguais(refeito: Any, lido: Any) -> bool:
    if type(refeito) is not type(lido):
        return False
    if isinstance(refeito, dict):
        return refeito.keys() == lido.keys() and all(
            _iguais(v, lido[k]) for k, v in refeito.items()
        )
    if isinstance(refeito, list):
        return len(refeito) == len(lido) and all(map(_iguais, refeito, lido))
    if isinstance(refeito, float):
        # Outro sistema pode arredondar a última casa de um logaritmo de outro jeito.
        return abs(refeito - lido) <= 1e-9
    return refeito == lido
