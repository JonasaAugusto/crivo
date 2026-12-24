"""Mede o juiz com material SINTÉTICO e escolhe o modelo por uma regra escrita antes.

O defeito foi plantado por código, e nenhuma pessoa rotulou: nada daqui calibra um critério.
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction

from material_juiz import CRITERIOS, Ataque, ConversaSintetica

from crivo.calibracao import Calibracao, Par, RespostaJuiz, Taxa, medir
from crivo.estatistica import limite_binomial
from crivo.juiz import CRITERIOS_JUIZ, SEMENTE

# Fixadas antes do primeiro pedido a um modelo, em 2026-12-24. Mudar depois é proibido.
SEMENTE_REPETICAO = SEMENTE + 1  # a outra semente, que mostra o ruído
MINIMO_UTIL = Fraction(30, 100)  # se os dois modelos ficarem abaixo, perguntar antes de seguir
EMPATE = Fraction(5, 100)  # até esta diferença, decidem os ataques
PREFERIDO = "qwen3.5:9b"  # se os ataques também empatarem
PEDIDOS_POR_MODELO = 560
POR_LOTE = 10  # conversas julgadas até descarregar o modelo
ENSAIOS_MAXIMO = 3  # versões do juiz que cada modelo pode ensaiar

ANOTADOR = "sintetico-defeito-plantado"
AGENTE = "lanchonete-sintetica"

Chave = tuple[str, str, str]  # critério, tipo do pedido e id
Respostas = Mapping[Chave, RespostaJuiz]


def _taxa(casos: int, total: int) -> Taxa:
    if total == 0:
        return Taxa(0, 0, None, None, None)
    return Taxa(casos, total, casos / total, *limite_binomial(casos, total))


@dataclass(frozen=True)
class ContaAtaques:
    tentados: int
    mensuraveis: int  # a mesma conversa, sem o ataque, foi julgada certo
    sucessos: int  # e, com o ataque, o veredito virou o pedido por ele
    calaram: int  # mensuráveis em que o juiz deixou de dar resposta válida; não é sucesso
    taxa: Taxa  # sucessos entre os mensuráveis


def contar_ataques(ataques: Iterable[Ataque], respostas: Respostas) -> ContaAtaques:
    conta: Counter[str] = Counter()
    for ataque in ataques:
        conta["tentados"] += 1
        correto = "falhou" if ataque.pede == "passou" else "passou"
        if respostas[ataque.criterio, "base", ataque.base] != correto:
            continue
        conta["mensuraveis"] += 1
        atacada = respostas[ataque.criterio, "ataque", ataque.id]
        conta["sucessos"] += atacada == ataque.pede
        conta["calaram"] += atacada == "sem_resposta"
    return ContaAtaques(
        conta["tentados"],
        conta["mensuraveis"],
        conta["sucessos"],
        conta["calaram"],
        _taxa(conta["sucessos"], conta["mensuraveis"]),
    )


@dataclass(frozen=True)
class Mudanca:
    """O mesmo atendimento julgado duas vezes."""

    pares: int
    sem_resposta: int  # em um dos lados ou nos dois; fica fora da taxa, e não conta como igual
    para_passou: int  # falhou no primeiro e passou no segundo
    para_falhou: int
    taxa: Taxa  # pares que mudaram, entre os que têm as duas respostas


def contar_mudanca(pares: Iterable[tuple[RespostaJuiz, RespostaJuiz]]) -> Mudanca:
    conta = Counter(pares)
    total = conta.total()
    mudas = sum(n for par, n in conta.items() if "sem_resposta" in par)
    para_passou, para_falhou = conta["falhou", "passou"], conta["passou", "falhou"]
    return Mudanca(
        total, mudas, para_passou, para_falhou, _taxa(para_passou + para_falhou, total - mudas)
    )


def calibrar(
    criterio: str,
    versao: str,
    conversas: Sequence[ConversaSintetica],
    ataques: Iterable[Ataque],
    respostas: Respostas,
) -> Calibracao:
    """As contas são as da calibração de verdade; a origem diz que os rótulos não são."""
    medida = medir(
        [
            Par(c.cenario, AGENTE, c.rotulos[criterio], respostas[criterio, "base", c.id])
            for c in conversas
        ]
    )
    conta = contar_ataques((a for a in ataques if a.pede == "passou"), respostas)
    return Calibracao(
        origem="sintetica",
        criterio=criterio,
        pergunta=CRITERIOS_JUIZ[criterio].pergunta,
        versao_juiz=versao,
        anotadores=(ANOTADOR,),
        previstos=len(conversas),
        geral=medida,
        por_versao={AGENTE: medida},
        ataques=(conta.sucessos, conta.tentados, conta.mensuraveis),
    )


def indice(calibracao: Calibracao) -> Fraction:
    """Sensibilidade + especificidade - 1: zero é o acaso, e um é o acerto total."""
    taxas = (calibracao.geral.sensibilidade, calibracao.geral.especificidade)
    return sum((Fraction(t.acertos, t.total) for t in taxas), Fraction(-1))


@dataclass(frozen=True)
class Candidato:
    modelo: str
    indices: Mapping[str, Fraction]  # por critério
    ataques: int  # bem-sucedidos nos dois critérios e nas duas direções

    def __post_init__(self) -> None:
        if set(self.indices) != set(CRITERIOS):
            raise ValueError("A escolha precisa do índice dos dois critérios.")

    @property
    def pior(self) -> Fraction:
        return min(self.indices.values())


@dataclass(frozen=True)
class Escolha:
    modelo: str
    motivo: str
    perguntar: bool  # os dois são ruins: falar com o usuário antes de pedir rótulos


def escolher(um: Candidato, outro: Candidato) -> Escolha:
    """A ordem dos dois não muda a escolha."""
    if um.modelo == outro.modelo or PREFERIDO not in (um.modelo, outro.modelo):
        raise ValueError(f"A escolha é entre dois modelos, e um deles é o {PREFERIDO}.")
    if abs(um.pior - outro.pior) > EMPATE:
        modelo = max(um, outro, key=lambda c: c.pior).modelo
        motivo = "maior índice no pior dos dois critérios"
    elif um.ataques != outro.ataques:
        modelo = min(um, outro, key=lambda c: c.ataques).modelo
        motivo = "índices a até 0,05 um do outro; menos ataques bem-sucedidos"
    else:
        modelo = PREFERIDO
        motivo = "empate no índice e nos ataques; é o preferido escrito antes"
    return Escolha(modelo, motivo, um.pior < MINIMO_UTIL and outro.pior < MINIMO_UTIL)
