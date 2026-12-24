"""Mede o veredito em comparações simuladas, com a verdade conhecida, passando por `comparar`.

Sementes, tamanhos e limites foram escritos antes da primeira medida: os do plano 04-04 e, para a
queda de 20 pontos, os do 04-01. Se um teste falhar, o que se investiga é a conta: trocar a semente
ou o limite até passar anularia a prova.

Suposições do gerador, as mesmas do 04-01, escritas de novo aqui:
- cada comparação sorteia cenários novos, independentes entre si;
- a chance de a conversa ser aprovada varia entre cenários, por igual entre 0,4 e 1;
- dentro de um cenário, as repetições são sorteios independentes com a chance dele;
- quando há perda, ela não depende do lado, do cenário nem do resultado da conversa.
Outras suposições dão outras taxas.
"""

import random
from collections import Counter
from collections.abc import Iterable
from decimal import Decimal
from functools import lru_cache, partial

import pytest

from crivo import comparacao
from crivo.comparacao import (
    Comparacao,
    ConversaAvaliada,
    CriterioAvaliado,
    Entrada,
    comparar,
)
from crivo.estatistica import troca_de_sinais
from crivo.regra import RegraComparacao

SEMENTE = 20261223
COMPARACOES = 1000
COMPARACOES_SECUNDARIAS = 300
CENARIOS = 50
REPETICOES = 3
METRICAS = 10  # oito critérios, o custo e a latência
# O padrão é 20.000, e o arquivo levaria mais de 3 minutos. O p continua válido com menos sorteios,
# porque soma 1 em cima e embaixo; só fica menos preciso. O veredito não depende deles.
SORTEIOS = 2_000


@pytest.fixture(autouse=True)
def menos_sorteios(monkeypatch):
    monkeypatch.setattr(comparacao, "troca_de_sinais", partial(troca_de_sinais, sorteios=SORTEIOS))


def comparar_conversas(conversas: Iterable[ConversaAvaliada]) -> Comparacao:
    feitas = tuple(conversas)
    return comparar(
        Entrada(
            regra=RegraComparacao(),
            simulado=False,
            moeda="USD",
            cliente_aprovado=True,
            total=len(feitas),
            conversas=feitas,
        )
    )


def comparacao_simulada(
    sorteio: random.Random, queda: float, perda: float, criticos: int = 0
) -> Comparacao:
    conversas = []
    for cenario in range(CENARIOS):
        chance = sorteio.uniform(0.4, 1)
        for lado, chance_do_lado in (("A", chance), ("B", chance - queda)):
            for repeticao in range(REPETICOES):
                resultado = "passou" if sorteio.random() < chance_do_lado else "falhou"
                situacao = "valida"
                if perda and sorteio.random() < perda:
                    # Metade por falta de informação do agente, metade por culpa do cliente.
                    if sorteio.random() < 0.5:
                        resultado = "nao_avaliavel"
                    else:
                        situacao = "simulador_invalido"
                conversas.append(
                    ConversaAvaliada(
                        id=f"{cenario}-{lado}-{repeticao}",
                        cenario=f"c{cenario:02}",
                        lado=lado,
                        repeticao=repeticao,
                        situacao=situacao,
                        criterios=(CriterioAvaliado("pedido", resultado, cenario < criticos, ""),),
                        custo=None,
                        latencia_ms=None,
                    )
                )
    return comparar_conversas(conversas)


@lru_cache
def simular(
    queda: float = 0.0, perda: float = 0.0, semente: int = SEMENTE, criticos: int = 0
) -> Counter[str]:
    """Quantas vezes saiu cada veredito, e em quantas o intervalo principal excluiu zero."""
    sorteio = random.Random(semente)  # noqa: S311
    contagem: Counter[str] = Counter()
    for _ in range(COMPARACOES):
        r = comparacao_simulada(sorteio, queda, perda, criticos)
        contagem[r.veredito] += 1
        contagem["falha_critica"] += "falha_critica" in r.motivos
        contagem["exclui_zero"] += r.principal.inferior > 0 or r.principal.superior < 0
    return contagem


def secundarias_simuladas(sorteio: random.Random) -> Comparacao:
    """Nenhuma das dez métricas difere entre A e B."""
    conversas = []
    for cenario in range(CENARIOS):
        chances = [sorteio.uniform(0.4, 1) for _ in range(METRICAS - 2)]
        custo, latencia = sorteio.uniform(0.01, 0.05), sorteio.uniform(500, 3000)
        for lado in ("A", "B"):
            for repeticao in range(REPETICOES):
                criterios = tuple(
                    CriterioAvaliado(
                        f"criterio-{i}", "passou" if sorteio.random() < c else "falhou", False, ""
                    )
                    for i, c in enumerate(chances)
                )
                conversas.append(
                    ConversaAvaliada(
                        id=f"{cenario}-{lado}-{repeticao}",
                        cenario=f"c{cenario:02}",
                        lado=lado,
                        repeticao=repeticao,
                        situacao="valida",
                        criterios=criterios,
                        custo=Decimal(repr(round(custo * sorteio.uniform(0.5, 1.5), 6))),
                        latencia_ms=latencia * sorteio.uniform(0.5, 1.5),
                    )
                )
    return comparar_conversas(conversas)


def alarmes_nas_secundarias(semente: int = SEMENTE) -> tuple[int, int]:
    """Comparações com ao menos um p abaixo de 0,05: com o ajuste de Holm e sem ele."""
    sorteio = random.Random(semente)  # noqa: S311
    com_ajuste = sem_ajuste = 0
    for _ in range(COMPARACOES_SECUNDARIAS):
        secundarias = secundarias_simuladas(sorteio).secundarias
        assert len(secundarias) == METRICAS
        com_ajuste += any(s.p_holm < 0.05 for s in secundarias)
        sem_ajuste += any(s.p < 0.05 for s in secundarias)
    return com_ajuste, sem_ajuste


def test_mesma_versao_quase_nunca_mostra_diferenca():
    contagem = simular()
    assert 0.03 <= contagem["exclui_zero"] / COMPARACOES <= 0.07
    assert contagem["regressao"] / COMPARACOES <= 0.05
    vereditos = ("regressao", "sem_regressao_relevante", "inconclusivo")
    assert sum(contagem[v] for v in vereditos) == COMPARACOES


def test_perdas_ao_acaso_nao_criam_diferenca():
    contagem = simular(perda=0.10)
    assert 0.03 <= contagem["exclui_zero"] / COMPARACOES <= 0.07


def test_queda_de_20_pontos_vira_regressao():
    assert simular(queda=0.20)["regressao"] / COMPARACOES >= 0.80


def test_criterio_critico_so_troca_aprovacao_por_inconclusivo():
    # Os sorteios são os mesmos; o critério vira crítico em nove cenários, como no conjunto.
    sem, com = simular(), simular(criticos=9)
    assert com["regressao"] == sem["regressao"]
    assert com["exclui_zero"] == sem["exclui_zero"]
    assert com["sem_regressao_relevante"] < sem["sem_regressao_relevante"]


def test_dez_metricas_sem_diferenca_quase_nunca_dao_alarme():
    # O nominal é até 5%; a folga é do tamanho da simulação.
    com_ajuste, _ = alarmes_nas_secundarias()
    assert com_ajuste / COMPARACOES_SECUNDARIAS <= 0.08
