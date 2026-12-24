"""O que a comparação diz a uma pessoa e a uma máquina."""

import json
import re
from dataclasses import replace
from decimal import Decimal

import pytest

from crivo.comparacao import (
    ConversaAvaliada,
    ConversaJulgada,
    CriterioAvaliado,
    Entrada,
    EntradaJuiz,
    FalhaCritica,
    comparar,
    comparar_juiz,
)
from crivo.regra import RegraComparacao
from crivo.relatorio import (
    AVISO_PLANTADO,
    Cabecalho,
    JuizRelatado,
    _codigo,
    _pontos,
    celulas,
    como_ler,
    curto,
    em_json,
    em_markdown,
    em_texto,
    juiz_em_texto,
    nome_da_medida,
)

CABECALHO = Cabecalho(
    base="base-1",
    nova="base-1",
    agentes={"A": "bot:um", "B": "bot:dois"},
    repeticoes=1,
    intercaladas=True,
    aviso="Modo simulado.",
)
LETRAS = {"P": "passou", "F": "falhou", "N": "nao_avaliavel"}


def entrada(*grupos: tuple[int, str, str], custo=None, latencia=None, **campos) -> Entrada:
    """Cada grupo é (quantos cenários, conversas de A, conversas de B), uma letra por conversa."""
    conversas, numero = [], 0
    for quantos, a, b in grupos:
        for _ in range(quantos):
            for lado, letras in (("A", a), ("B", b)):
                conversas += [
                    ConversaAvaliada(
                        id=f"c{numero}-{lado}-{i}",
                        cenario=f"c{numero:02}",
                        lado=lado,
                        repeticao=i,
                        situacao="valida",
                        criterios=(CriterioAvaliado("pedido", LETRAS[letra], False, "texto"),),
                        custo=custo and custo[lado],
                        latencia_ms=latencia and latencia[lado],
                    )
                    for i, letra in enumerate(letras)
                ]
            numero += 1
    base = Entrada(
        regra=RegraComparacao(),
        simulado=True,
        moeda="BRL",
        cliente_aprovado=True,
        total=len(conversas),
        conversas=tuple(conversas),
    )
    return replace(base, **campos)


def critica(numero: int = 0, **campos) -> FalhaCritica:
    base = FalhaCritica(
        cenario=f"cenario-{numero}",
        criterio="nao-confirmou",
        conversa=f"conversa-{numero}",
        evidencia="confirmou o pedido",
        repeticoes=1,
        situacao="valida",
        tipo="nova",
        impede=True,
    )
    return replace(base, **campos)


def com_criticas(*criticas: FalhaCritica):
    """Aprovada pela média, e impedida pelas falhas críticas dadas."""
    return replace(
        comparar(entrada((50, "P", "P"))),
        veredito="inconclusivo",
        motivos=("falha_critica",),
        criticas=criticas,
    )


def lido(comparacao, cabecalho=CABECALHO) -> dict:
    return json.loads(em_json(cabecalho, comparacao, "BRL"))


REGRESSAO = [(40, "P", "P"), (10, "P", "F")]


def test_json_inteiro_de_um_caso():
    custo = {"A": Decimal("0.01"), "B": Decimal("0.03")}
    comparacao = comparar(entrada(*REGRESSAO, custo=custo))
    dados = lido(comparacao)
    diferenca = {
        "cenarios": 50,
        "valor": -0.2,
        "inferior": pytest.approx(-0.3148, abs=1e-4),
        "superior": pytest.approx(-0.0852, abs=1e-4),
        "confianca_pct": 95,
        "metodo": "t",
        "pioraram": 10,
        "melhoraram": 0,
        "minima_detectavel": pytest.approx(0.1633, abs=1e-3),
    }
    ps = {medida.nome: (medida.p, medida.p_holm) for medida in comparacao.secundarias}
    assert dados == {
        "formato": 1,
        "veredito": "regressao",
        "codigo": 1,
        "motivos": [],
        "explicacoes": [],
        "base": "base-1",
        "nova": "base-1",
        "agentes": {"A": "bot:um", "B": "bot:dois"},
        "repeticoes": 1,
        "intercaladas": True,
        "aviso": "Modo simulado.",
        "demonstracao": None,
        "faltam_conversas": 0,
        "regra": {
            "margem_pp": 10,
            "minimo_cenarios": 50,
            "perda_maxima_pct": 20,
            "metrica": "conversa_aprovada",
            "confianca_pct": 95,
            "versao": 1,
        },
        "cenarios": 50,
        "fora": [],
        "diferenca": diferenca,
        "contando_perdidas": diferenca,
        "faltam": None,
        "lados": {
            lado: {
                "conversas": 50,
                "aprovadas": aprovadas,
                "perdidas": {"simulador_invalido": 0, "erro_simulador": 0, "nao_avaliavel": 0},
            }
            for lado, aprovadas in (("A", 50), ("B", 40))
        },
        "criticas_total": 0,
        "criticas": [],
        "moeda": "BRL",
        "secundarias": [
            {
                "nome": "pedido",
                "unidade": "pp",
                "cenarios": 50,
                "sem_dado": 0,
                "a": 1.0,
                "b": 0.8,
                "diferenca": -0.2,
                "intervalo": [diferenca["inferior"], diferenca["superior"]],
                "p": ps["pedido"][0],
                "p_holm": ps["pedido"][1],
            },
            {
                "nome": "custo",
                "unidade": "moeda",
                "cenarios": 50,
                "sem_dado": 0,
                "a": "0.01",
                "b": "0.03",
                "diferenca": "0.02",
                "intervalo": ["0.02", "0.02"],
                "p": ps["custo"][0],
                "p_holm": ps["custo"][1],
            },
            {
                "nome": "latencia",
                "unidade": "ms",
                "cenarios": 0,
                "sem_dado": 50,
                "a": None,
                "b": None,
                "diferenca": None,
                "intervalo": None,
                "p": None,
                "p_holm": None,
            },
        ],
    }


def test_json_igual_para_a_mesma_entrada_e_com_campos_em_ordem_fixa():
    textos = {em_json(CABECALHO, comparar(entrada(*REGRESSAO)), "BRL") for _ in range(2)}
    trocado = replace(CABECALHO, agentes={"B": "bot:dois", "A": "bot:um"})
    textos.add(em_json(trocado, comparar(entrada(*REGRESSAO)), "BRL"))
    (texto,) = textos
    assert texto.endswith("}\n")


def test_json_de_execucao_incompleta_nao_traz_nenhum_numero():
    comparacao = comparar(entrada(*REGRESSAO, total=101))
    dados = lido(comparacao, replace(CABECALHO, faltam_conversas=1))
    assert (dados["veredito"], dados["codigo"]) == ("inconclusivo", 2)
    assert dados["motivos"] == ["incompleta"]
    assert dados["faltam_conversas"] == 1
    for campo in (
        "cenarios",
        "fora",
        "diferenca",
        "contando_perdidas",
        "faltam",
        "lados",
        "criticas_total",
        "criticas",
        "secundarias",
    ):
        assert dados[campo] is None, campo


def test_json_sem_regra_traz_os_numeros_e_a_regra_nula():
    dados = lido(comparar(entrada(*REGRESSAO, regra=None)))
    assert dados["regra"] is None
    assert (dados["motivos"], dados["codigo"]) == (["sem_regra"], 2)
    assert dados["explicacoes"][0].startswith("Sem regra: ")
    assert dados["diferenca"]["valor"] == -0.2


def test_json_recusa_numero_que_nao_e_finito():
    comparacao = comparar(entrada(*REGRESSAO))
    for ruim in (float("nan"), float("inf")):
        for campo in ("media", "inferior"):
            quebrado = replace(comparacao.principal, **{campo: ruim})
            with pytest.raises(ValueError):
                em_json(CABECALHO, replace(comparacao, principal=quebrado), "BRL")
    custo = replace(comparacao.secundarias[1], a=float("nan"), intervalo=(0.0, 0.0))
    with pytest.raises(ValueError):
        em_json(CABECALHO, replace(comparacao, secundarias=(custo,)), "BRL")


def test_com_cinco_cenarios_a_minima_detectavel_nao_existe():
    dados = lido(comparar(entrada((5, "P", "P"))))
    assert dados["diferenca"]["minima_detectavel"] is None
    assert dados["faltam"] == 45


def test_medida_de_um_cenario_so_nao_mostra_numero_sem_intervalo():
    pedido = lido(comparar(entrada((1, "P", "F"))))["secundarias"][0]
    assert pedido["cenarios"] == 1
    assert (pedido["a"], pedido["b"], pedido["diferenca"], pedido["intervalo"]) == (None,) * 4


def test_custo_muito_pequeno_nao_sai_em_notacao_cientifica():
    custo = {"A": Decimal("0.0000001"), "B": Decimal("0.0000003")}
    medida = lido(comparar(entrada((50, "P", "P"), custo=custo)))["secundarias"][1]
    assert (medida["a"], medida["b"]) == ("0.0000001", "0.0000003")


def test_lista_longa_de_criticas_e_cortada_e_diz_quantas_faltam():
    criticas = [critica(n) for n in range(23)]
    dados = lido(com_criticas(critica(99, impede=False), *criticas))
    assert dados["criticas_total"] == 24
    assert [c["conversa"] for c in dados["criticas"]] == [f"conversa-{n}" for n in range(20)]
    (explicacao,) = dados["explicacoes"]
    assert explicacao.endswith("conversa-18, conversa-19 e mais 3.")
    vinte = lido(com_criticas(*criticas[:20]))
    assert vinte["explicacoes"][0].endswith("conversa-18, conversa-19.")


def test_texto_de_fora_no_json_e_uma_linha_curta_sem_controle_nem_ordem():
    hostil = "a\n::error::x\u202e\x1b[2J ##[add-mask]z ##vso[task.complete] " + "y" * 300
    dados = lido(
        com_criticas(critica(evidencia=hostil, cenario=hostil, criterio=hostil)),
        replace(CABECALHO, agentes={"A": hostil, "B": "\u200b"}),
    )
    (falha,) = dados["criticas"]
    textos = (falha["evidencia"], falha["cenario"], falha["criterio"], dados["agentes"]["A"])
    for texto in textos:
        assert texto.startswith("a ::error::x [2J # #[add-mask]z # #vso[task.complete] yyy")
        assert len(texto) <= 202
        assert texto.isprintable()
    assert dados["agentes"]["B"] == "(vazio)"


def test_demonstracao_diz_que_os_20_pontos_foram_plantados():
    plantado = "crivo.demo.lanchonete_regressao:responder"
    for lado in "AB":
        cabecalho = replace(CABECALHO, agentes=CABECALHO.agentes | {lado: plantado})
        assert lido(comparar(entrada(*REGRESSAO)), cabecalho)["demonstracao"] == AVISO_PLANTADO
    assert "20 pontos de queda foram plantados" in AVISO_PLANTADO


def texto(comparacao, cabecalho=CABECALHO) -> str:
    return em_texto(cabecalho, comparacao, "BRL")


def test_texto_da_regressao():
    assert texto(comparar(entrada(*REGRESSAO))).splitlines() == [
        "Nenhuma falha crítica nova nem que piorou.",
        "Resultado: a versão B piorou",
        "Mesmo no melhor caso do intervalo, B fica abaixo de A.",
        "Diferença (B - A): -20,0 pontos percentuais, em 50 cenários; intervalo de 95%: de -31,5 "
        "a -8,5",
        "Margem tolerada, fixada antes da execução: 10 pontos. Diferença mínima detectável: 16,3 "
        "pontos, com 80% de chance de percebê-la",
        "Nenhuma conversa se perdeu",
    ]


def test_texto_da_aprovacao_nega_a_igualdade():
    linhas = texto(comparar(entrada((50, "P", "P")))).splitlines()
    assert linhas[1:3] == [
        "Resultado: sem regressão relevante",
        "Se B piorou, foi menos que a margem de 10 pontos. Isso não quer dizer que as versões são "
        "iguais.",
    ]
    assert "de -7,1 a +7,1" in linhas[3]


def test_queda_menor_que_a_margem_e_dita():
    regra = RegraComparacao(margem_pp=50)
    linhas = texto(comparar(entrada(*REGRESSAO, regra=regra))).splitlines()
    assert linhas[2] == "Houve queda, menor que a margem."


def test_amostra_pequena_diz_quantos_cenarios_faltam():
    linhas = texto(comparar(entrada((5, "P", "P")))).splitlines()
    assert linhas[1] == "Resultado: não dá para afirmar"
    assert "Há só 5 cenários comparáveis, e a regra pede ao menos 50." in linhas
    assert "Faltam 45 cenários comparáveis para o mínimo de 50." in linhas
    assert "nenhuma; com 5 cenários, nem a mudança em todos seria percebida" in linhas[-2]


def test_falta_um_cenario_no_singular():
    assert "Falta 1 cenário comparável para" in texto(comparar(entrada((49, "P", "P"))))


def test_um_cenario_so_nao_mostra_numero_sem_intervalo():
    saida = texto(comparar(entrada((1, "P", "F"))))
    assert "Há só 1 cenário comparável" in saida
    assert "Diferença" not in saida


def test_execucao_incompleta_diz_como_continuar_e_nao_mostra_numeros():
    cabecalho = replace(CABECALHO, faltam_conversas=3, retomar=("um", "dois"))
    assert texto(comparar(entrada(*REGRESSAO, total=103)), cabecalho).splitlines() == [
        "Falhas críticas: não conferidas, porque a execução não terminou.",
        "Resultado: não dá para afirmar",
        "A execução não terminou. Os números só aparecem quando todas as conversas previstas "
        "acabarem. Faltam 3 conversas. Para continuar: crivo retomar um e crivo retomar dois",
    ]


def test_sem_regra_e_cliente_nao_aprovado_vem_em_destaque():
    saida = texto(comparar(entrada(*REGRESSAO, regra=None))).splitlines()
    assert saida[2].startswith("ATENÇÃO. Sem regra: ")
    assert "Margem tolerada: nenhuma foi fixada antes da execução." in "\n".join(saida)
    saida = texto(comparar(entrada((5, "P", "P"), cliente_aprovado=False))).splitlines()
    assert saida[2].startswith("ATENÇÃO. Comparação não confiável: ")
    assert saida[2].endswith("Use clientes por roteiro.")
    assert "Faltam" not in "\n".join(saida)


def test_as_conversas_a_ler_vem_primeiro_tambem_com_regressao():
    criticas = [critica(n) for n in range(7)]
    regressao = replace(comparar(entrada(*REGRESSAO)), criticas=tuple(criticas))
    for comparacao in (com_criticas(*criticas), regressao):
        linhas = texto(comparacao).splitlines()
        assert linhas[0] == "Falhas críticas: 7 (7 novas)"
        assert linhas[1].endswith(
            "leia as conversas " + ", ".join(f"conversa-{n}" for n in range(5)) + " e mais 2."
        )
        assert linhas[2] == "- cenario-0, nao-confirmou: confirmou o pedido"
        assert linhas[4].startswith("Resultado: ")


def test_titulo_separa_a_nova_da_que_piorou():
    comparacao = com_criticas(critica(1), critica(2, tipo="piorou"), critica(3, tipo="piorou"))
    assert texto(comparacao).startswith("Falhas críticas: 3 (1 nova e 2 que pioraram)\n")


def test_no_pior_caso_o_texto_tem_15_linhas():
    comparacao = comparar(entrada((40, "PN", "PN"), (9, "P", "N"), cliente_aprovado=False))
    comparacao = replace(
        comparacao,
        motivos=(
            "falha_critica",
            "cliente_nao_aprovado",
            "poucos_cenarios",
            "perda_alta",
            "intervalo_largo",
            "depende_das_perdidas",
        ),
        criticas=tuple(critica(n) for n in range(9)),
    )
    plantado = CABECALHO.agentes | {"B": "crivo.demo.lanchonete_regressao:responder"}
    linhas = texto(comparacao, replace(CABECALHO, agentes=plantado)).splitlines()
    assert len(linhas) <= 15
    assert "Conversas demais se perderam (A, 40 de 89; B, 49 de 89)." in "\n".join(linhas)
    assert linhas[-1] == AVISO_PLANTADO


@pytest.mark.parametrize(
    ("proporcao", "esperado"),
    [
        (-0.2, "-20,0"),
        (-0.0996, "-9,96"),
        (-0.1004, "-10,04"),
        (-0.1, "-10,0"),
        (-0.0001, "-0,01"),
        (-1e-12, "0,0"),
        (-0.0, "0,0"),
        (0.0312, "3,1"),
    ],
)
def test_arredondar_nao_muda_o_lado_da_margem_nem_o_sinal(proporcao, esperado):
    assert _pontos(proporcao, RegraComparacao()) == esperado


def md(comparacao, cabecalho=CABECALHO) -> str:
    return em_markdown(cabecalho, comparacao, "BRL")


def resultado(comparacao, cabecalho=CABECALHO) -> str:
    """O bloco do resultado, até a tabela."""
    return md(comparacao, cabecalho).split("## Resultado: ")[1].split("\n\n|")[0]


def test_markdown_inteiro_da_regressao():
    custo = {"A": Decimal("0.01"), "B": Decimal("0.03")}
    comparacao = comparar(entrada(*REGRESSAO, custo=custo, latencia={"A": 12.5, "B": 1200.0}))
    assert (
        md(comparacao)
        == """# Comparação entre versões

## Nenhuma falha crítica nova nem que piorou.

## Resultado: a versão B piorou

Mesmo no melhor caso do intervalo, B fica abaixo de A.

| Versão | Conversas | Aprovadas | Perdidas |
|---|---|---|---|
| A | 50 | 50 | 0 |
| B | 50 | 40 | 0 |

- Diferença (B - A): -20,0 pontos percentuais, em 50 cenários; intervalo de 95%: de -31,5 a -8,5
- Margem tolerada, fixada antes da execução: 10 pontos
- Diferença mínima detectável: 16,3 pontos, com 80% de chance de percebê-la
- Nenhuma conversa se perdeu

## Outras medidas

| Medida | Cenários | A | B | Diferença (B - A) | Intervalo de 95% | p ajustado |
|---|---|---|---|---|---|---|
| critério `pedido` | 50 | 100,0% | 80,0% | -20,0 pontos | de -31,5 a -8,5 | 0,002 |
| custo do agente por conversa | 50 | BRL 0,0100 | BRL 0,0300 | BRL 0,0200 | \
de BRL 0,0200 a BRL 0,0200 | menor que 0,001 |
| latência média do agente | 50 | 12,5 ms | 1.200 ms | 1.188 ms | de 1.188 ms a 1.188 ms | \
menor que 0,001 |

Estas medidas não mudam o resultado. O p é ajustado por Holm, porque são várias; o intervalo de \
95% não é ajustado.

## Como ler

- Versão A: `bot:um`
- Versão B: `bot:dois`
- Método: Intervalo t de Student sobre a diferença de cada cenário. Supõe que a média dessas \
diferenças seja quase normal.
- Premissa: O cenário é a unidade da conta, e não a conversa. O intervalo vale para cenários \
parecidos com estes e independentes entre si; eles foram escritos, e não sorteados.
- Conversa aprovada é a que passou em todos os critérios. A perdida não foi avaliada até o fim e \
fica fora da conta principal.
- Modo simulado.
- Origem: execução `base-1`, com 1 repetição por cenário.
"""
    )


def test_markdown_da_aprovacao():
    assert resultado(comparar(entrada((50, "P", "P")))) == (
        "sem regressão relevante\n\n"
        "Se B piorou, foi menos que a margem de 10 pontos. Isso não quer dizer que as versões são "
        "iguais."
    )


def test_markdown_de_cada_motivo_que_vem_do_calculo():
    casos = {
        "sem_regra": (
            entrada((50, "P", "P"), regra=None),
            "> [!WARNING]\n> **Sem regra:** a execução é antiga e não gravou uma margem antes da "
            "primeira conversa. Os números são só informativos.",
        ),
        "poucos_cenarios": (
            entrada((49, "P", "P")),
            "Há só 49 cenários comparáveis, e a regra pede ao menos 50.\n\nFalta 1 cenário "
            "comparável para o mínimo de 50.",
        ),
        "perda_alta": (
            entrada((50, "PPPPP", "PPPPP"), (13, "P", "N" * 20)),
            "Conversas demais se perderam (A, 0 de 263; B, 260 de 510). O limite por lado é 20%."
            "\n\nO resultado muda se as conversas perdidas contarem como falha.",
        ),
        "intervalo_largo": (
            entrada((38, "P", "P"), (6, "P", "F"), (6, "F", "P")),
            "O intervalo é largo demais: a versão B pode estar até 14,1 pontos pior ou 14,1 "
            "melhor.\n\nFaltam cerca de 145 cenários, se a diferença real for zero. É estimativa.",
        ),
    }
    for motivo, (dados, esperado) in casos.items():
        comparacao = comparar(dados)
        assert motivo in comparacao.motivos
        assert resultado(comparacao) == f"não dá para afirmar\n\n{esperado}", motivo


def test_markdown_de_cliente_nao_aprovado():
    assert resultado(comparar(entrada((5, "P", "P"), cliente_aprovado=False))) == (
        "não dá para afirmar\n\n> [!WARNING]\n> **Comparação não confiável:** o cliente simulado "
        "por LLM não foi aprovado na medida e pode reprovar o agente sem culpa dele. Mais cenários "
        "não resolvem. O cliente por LLM não passou na medida de confiança, ou não foi medido. Os "
        "números servem para explorar, e não para decidir. Use clientes por roteiro.\n\n"
        "Há só 5 cenários comparáveis, e a regra pede ao menos 50.\n\nO intervalo é largo "
        "demais: a versão B pode estar até 52,2 pontos pior ou 52,2 melhor."
    )


def test_markdown_de_execucao_incompleta():
    saida = md(comparar(entrada(*REGRESSAO, total=101)), replace(CABECALHO, faltam_conversas=1))
    assert "## Falhas críticas: não conferidas, porque a execução não terminou." in saida
    assert "previstas acabarem. Falta 1 conversa.\n" in saida
    assert "|" not in saida
    assert "Diferença" not in saida


def test_markdown_das_criticas():
    comparacao = com_criticas(
        critica(1, impede=False, situacao="simulador_invalido"),
        critica(2, impede=False),
        critica(3, tipo="piorou", repeticoes=2),
    )
    saida = md(comparacao, replace(CABECALHO, repeticoes=3))
    assert (
        saida.split("\n\n## Resultado")[0]
        == """# Comparação entre versões

## Falhas críticas: 3 (2 novas e 1 que piorou)

**Falha crítica nova ou que piorou: leia as conversas conversa-3.**

Aviso, e não prova de regressão: uma falha em poucas repetições pode ser acaso.

- Piorou: cenário `cenario-3`, critério `nao-confirmou`, falhou em 2 de 3 repetições de B; já \
falhava em A, em proporção menor.
  - Conversa: `conversa-3`
  - Evidência: `confirmou o pedido`
- Nova: cenário `cenario-1`, critério `nao-confirmou`, falhou em 1 de 3 repetições de B.
  - Conversa: `conversa-1`
  - Evidência: `confirmou o pedido`
  - Não impede a aprovação: só foi vista com cliente simulado inválido, e a culpa pode não ser do \
agente.
- Nova: cenário `cenario-2`, critério `nao-confirmou`, falhou em 1 de 3 repetições de B.
  - Conversa: `conversa-2`
  - Evidência: `confirmou o pedido`
  - Não impede a aprovação: em A, o critério não foi avaliado em nenhuma conversa com cliente \
válido, e não dá para dizer que passava."""
    )
    assert "Uma falha crítica nova, ou que piorou, nunca deixa aprovar" in resultado(comparacao)


def test_markdown_corta_a_lista_de_criticas_e_cabe_no_resumo_do_github():
    longa = "x " * 5000
    saida = md(com_criticas(*(critica(n, evidencia=longa, cenario=longa) for n in range(500))))
    assert saida.count("  - Evidência: ") == 20
    assert "conversa-19 e mais 480.**" in saida
    assert "Falhas críticas que não couberam aqui: 480." in saida
    assert len(saida.encode()) < 50_000


def test_markdown_com_perdas_diz_por_que_e_faz_a_segunda_conta():
    comparacao = comparar(entrada((50, "PPPPPPPP", "PPPPPPPP"), (1, "P", "N")))
    saida = md(comparacao)
    assert "| B | 401 | 400 | 1 (critério não avaliável: 1) |" in saida
    assert "Fora da conta, sem conversa que valha em um dos lados: `c50`." in saida
    assert "- Contando as conversas perdidas como falha: -2,0 pontos, em 51 cenários; " in saida
    assert "; mesmo resultado\n" in saida or "; o resultado muda\n" in saida


def test_metodos_premissa_e_momentos_diferentes():
    metodos = {
        "Menos de dez cenários mudaram": entrada((48, "P", "P"), (2, "P", "F")),
        "A diferença foi a mesma em todos": entrada((50, "P", "P")),
        "Intervalo t de Student": entrada(*REGRESSAO),
    }
    for trecho, dados in metodos.items():
        saida = md(comparar(dados))
        assert f"- Método: {trecho}" in saida
        assert "parecidos com estes e independentes entre si" in saida
        assert "momentos diferentes" not in saida
    separadas = replace(CABECALHO, nova="nova-2", intercaladas=False)
    saida = md(comparar(entrada(*REGRESSAO)), separadas)
    assert "- As versões rodaram em momentos diferentes; uma mudança no modelo" in saida
    assert "A na execução `base-1`, B na execução `nova-2`" in saida


def test_medida_sem_dado_ou_com_poucos_cenarios_nunca_e_zero():
    saida = md(comparar(entrada((5, "P", "P"))))
    assert re.search(r"critério `pedido` \| 5 \|.* \| poucos cenários para testar \|", saida)
    custo = r"custo do agente por conversa \| 0 \(falta dado em 5\)( \| não informado){5} \|"
    assert re.search(custo, saida)
    saida = md(comparar(entrada((1, "P", "F"))))
    assert "Sem números: o intervalo precisa de ao menos dois cenários comparáveis." in saida
    assert "sem intervalo nem número: critério `pedido`.\n" in saida
    assert "| critério" not in saida


def test_resultado_nao_usa_palavras_que_prometem_demais():
    for dados in (entrada(*REGRESSAO), entrada((50, "P", "P")), entrada((5, "P", "P"))):
        bloco = resultado(comparar(dados)).replace("não quer dizer que as versões são iguais", "")
        assert not re.search("igua|comprovad|significativ", bloco)


def test_demonstracao_em_destaque_no_markdown():
    plantado = {"A": "bot:um", "B": "crivo.demo.lanchonete_regressao:responder"}
    saida = md(comparar(entrada(*REGRESSAO)), replace(CABECALHO, agentes=plantado))
    assert "> [!WARNING]\n> **Demonstração:** os 20 pontos de queda foram plantados." in saida
    assert "Demonstração" not in md(comparar(entrada(*REGRESSAO)))


HOSTIS = [
    "a | b",
    "`",
    "``` fim",
    "`` ` ```` x",
    "[x](http://exemplo.test)",
    "<script>alert(1)</script>",
    "![](http://exemplo.test/p.png)",
    "@nome #1",
    "antes\n\n# título\r\n::error::x",
    "direita\u202eesquerda\u2066\u200b",
    "$x$ --> <!-- &lt; ~~~",
    "\\",
    "",
]


@pytest.mark.parametrize("hostil", HOSTIS)
def test_texto_de_fora_fica_dentro_do_trecho_de_codigo(hostil):
    comparacao = com_criticas(critica(evidencia=hostil, cenario=hostil, criterio=hostil))
    medida = replace(comparacao.secundarias[0], nome=hostil)
    comparacao = replace(comparacao, secundarias=(medida,), fora=(hostil,))
    saida = md(comparacao, replace(CABECALHO, agentes={"A": hostil, "B": hostil}))
    normal = md(
        replace(
            com_criticas(critica(evidencia="z", cenario="z", criterio="z")),
            secundarias=(replace(medida, nome="z"),),
            fora=("z",),
        ),
        replace(CABECALHO, agentes={"A": "z", "B": "z"}),
    )
    # Retirados os trechos de código, sobra o mesmo documento: nada escapou deles.
    codigo = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
    assert codigo.sub("", saida) == codigo.sub("", normal)
    assert all(c == "\n" or c.isprintable() for c in saida)
    for linha in saida.splitlines():
        assert not linha.lstrip(" -").startswith(("`", "::", "##["))
        if linha.startswith("| critério"):
            assert linha.count("|") == 8


def test_cerca_maior_que_as_crases_do_texto():
    assert _codigo("a``b") == "```a``b```"
    assert _codigo("`a") == "`` `a ``"
    assert _codigo("a|b", tabela=True) == "`a¦b`"


def test_mesmas_frases_sem_a_escrita_do_markdown():
    """O painel escreve texto de fora do jeito dele, e o resto sai igual ao relatório."""
    comparacao = comparar(entrada(*REGRESSAO, custo={"A": Decimal(1), "B": Decimal(2)}))
    saida = md(comparacao).replace("`", "")
    for linha in como_ler(CABECALHO, comparacao, curto):
        assert f"- {linha}\n" in saida
    for medida in comparacao.secundarias:
        partes = [nome_da_medida(medida, curto), *celulas(medida, "BRL", curto)]
        assert f"| {' | '.join(partes)} |" in saida
    assert celulas(comparacao.secundarias[1], "R$", curto)[1] == "R$ 1,0000"


# Juiz


def com_juiz(resposta_b="falhou", *, nao_calibrado=(), codigo=1, **campos) -> tuple:
    """A comparação aprovada e o que o juiz disse dela, com 50 conversas de cada lado."""
    regra = RegraComparacao(versao=2, criterios_juiz=("foi-cordial",))
    calculada = comparar(entrada((50, "P", "P"), regra=regra))
    conversas = tuple(
        ConversaJulgada(f"c{n}-{lado}-0", f"c{n:02}", lado, True, resposta)
        for n in range(50)
        for lado, resposta in (("A", "passou"), ("B", resposta_b))
    )
    dele = EntradaJuiz("foi-cordial", conversas, tuple(nao_calibrado))
    resultados = comparar_juiz(calculada, [dele], regra)
    versoes = {"foi-cordial": "juiz@1-abc"}
    return calculada, JuizRelatado("m:1b", codigo, None, versoes, resultados, **campos)


def test_sem_juiz_as_tres_formas_nao_mudam():
    calculada, _ = com_juiz()
    for forma in (em_json, em_markdown):
        inteiro = forma(CABECALHO, calculada, "BRL")
        assert forma(CABECALHO, calculada, "BRL", None) == inteiro
        assert "Juiz" not in inteiro and '"juiz"' not in inteiro


def test_juiz_que_reprova_nao_troca_o_resultado_principal():
    calculada, juiz = com_juiz()
    dados = json.loads(em_json(CABECALHO, calculada, "BRL", juiz))
    assert (dados["veredito"], dados["codigo"]) == ("sem_regressao_relevante", 0)
    assert dados["juiz"]["codigo_final"] == 1
    inteiro = em_markdown(CABECALHO, calculada, "BRL", juiz)
    assert "> **O juiz reprovou a versão B:**" in inteiro
    assert "## Resultado: sem regressão relevante" in inteiro
    # Sem calibração desta versão, o erro não é conhecido, e isso é dito.
    assert "Erro do juiz: não medido para esta versão." in inteiro


def test_juiz_que_nao_reprova_nao_ganha_destaque():
    calculada, juiz = com_juiz("passou", codigo=0)
    inteiro = em_markdown(CABECALHO, calculada, "BRL", juiz)
    assert "O juiz reprovou" not in inteiro and "calibrado, e não reprova" in inteiro
    assert "nunca aprovar" in juiz_em_texto(calculada, juiz)


def test_juiz_escondido_nao_traz_numero_nem_criterio():
    calculada, _ = com_juiz()
    juiz = JuizRelatado("m:1b", 0, "Há uma rodada aberta.")
    dados = json.loads(em_json(CABECALHO, calculada, "BRL", juiz))["juiz"]
    assert dados == {
        "modelo": "m:1b",
        "codigo_final": 0,
        "escondido": "Há uma rodada aberta.",
        "criterios": [],
    }
    assert juiz_em_texto(calculada, juiz).splitlines()[1:] == [
        "Há uma rodada aberta. Até lá, o juiz não muda o resultado da comparação."
    ]


def test_texto_de_fora_no_motivo_do_juiz_nao_vira_marca_nem_ordem():
    hostil = "![x](http://a) <b>oi</b> `c`\n##[error] tudo\x1b[2J"
    calculada, juiz = com_juiz(nao_calibrado=[hostil], codigo=0)
    inteiro = em_markdown(CABECALHO, calculada, "BRL", juiz)
    assert r"\!\[x\](http://a) \<b\>oi\</b\> \`c\`" in inteiro
    for texto_dele in (inteiro, juiz_em_texto(calculada, juiz)):
        assert "\x1b" not in texto_dele and "##[" not in texto_dele
