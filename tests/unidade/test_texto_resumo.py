from dataclasses import replace
from decimal import Decimal
from uuid import UUID

import pytest

from crivo.banco.resumo import Resumo, SimuladorLado, UsoPapel
from crivo.texto_resumo import formatar_resumo

ID = UUID("00000000-0000-0000-0000-000000000001")

AGENTE = UsoPapel(
    lado="A",
    papel="agente",
    modelos=("ficticio-1",),
    chamadas=10,
    custo=Decimal("1.23450000"),
    sem_custo=0,
    debitado_sem_confirmacao=Decimal(0),
    tokens_entrada=12345,
    tokens_saida=678,
    sem_tokens=0,
    latencia_mediana_ms=1234.0,
    latencia_p95_ms=2900.0,
)
ROTEIRO = replace(
    AGENTE,
    papel="simulador",
    modelos=("roteiro",),
    custo=Decimal(0),
    tokens_entrada=None,
    tokens_saida=None,
    sem_tokens=10,
    latencia_mediana_ms=0.0,
    latencia_p95_ms=0.0,
)
SEM_USO = replace(
    AGENTE,
    modelos=(),
    custo=None,
    sem_custo=10,
    tokens_entrada=None,
    tokens_saida=None,
    sem_tokens=10,
    latencia_mediana_ms=None,
    latencia_p95_ms=None,
)
RESUMO = Resumo(
    execucao_id=ID,
    modo="simulado",
    estado="concluida",
    motivo=None,
    rotulo=None,
    repeticoes=1,
    moeda="USD",
    teto=None,
    gasto=Decimal("1.2345"),
    reservado=Decimal(0),
    total=5,
    concluidas=5,
    pares=None,
    pares_completos=None,
    criterios={"A": (12, 1, 2)},
    agentes={"A": "modulo:funcao"},
    papeis=(AGENTE, ROTEIRO),
    simulador={},
)


def com_agente(**campos) -> str:
    return formatar_resumo(replace(RESUMO, papeis=(replace(AGENTE, **campos),)))


def test_execucao_completa_de_uma_versao():
    assert formatar_resumo(RESUMO) == (
        "Execução 00000000-0000-0000-0000-000000000001\n"
        "Estado: concluída\n"
        "Conversas: 5 de 5\n"
        "Gasto contabilizado: USD 1,2345; sem teto\n"
        "\n"
        "Agente: modulo:funcao\n"
        "  Critérios: 12 passaram, 1 falhou, 2 não avaliáveis\n"
        "  Agente (ficticio-1): 10 chamadas\n"
        "    custo: USD 1,2345\n"
        "    12.345 tokens de entrada, 678 tokens de saída\n"
        "    latência: mediana 1,2 s, p95 2,9 s\n"
        "  Cliente simulado (roteiro, sem LLM): 10 chamadas"
    )


def test_comparacao_parcial_com_custo_incompleto():
    parcial = replace(
        AGENTE,
        custo=Decimal("0.02"),
        sem_custo=3,
        debitado_sem_confirmacao=Decimal("0.15"),
        sem_tokens=3,
    )
    juiz = replace(
        AGENTE, lado="B", papel="juiz", modelos=("ficticio-2",), chamadas=1, tokens_saida=1
    )
    resumo = replace(
        RESUMO,
        estado="pausada_por_teto",
        motivo="O teto de custo foi atingido.",
        rotulo="prompt novo",
        teto=Decimal(2),
        gasto=Decimal("1.4045"),
        reservado=Decimal("0.05"),
        total=10,
        concluidas=7,
        pares=5,
        pares_completos=3,
        criterios={"A": (4, 0, 0), "B": (0, 0, 0)},
        agentes={"A": "modulo:antigo", "B": "modulo:novo"},
        papeis=(parcial, juiz),
    )
    assert formatar_resumo(resumo) == (
        "Execução 00000000-0000-0000-0000-000000000001\n"
        "Rótulo: prompt novo\n"
        "Estado: pausada por teto\n"
        "Motivo: O teto de custo foi atingido.\n"
        "Resultado parcial: 7 de 10 conversas\n"
        "Pares completos: 3 de 5\n"
        "Gasto contabilizado: USD 1,4045 (custo não informado em 3 de 11 chamadas); "
        "teto: USD 2,0000\n"
        "Reservado para chamadas em andamento: USD 0,0500\n"
        "\n"
        "Versão A: modulo:antigo\n"
        "  Critérios: 4 passaram, 0 falharam, 0 não avaliáveis\n"
        "  Agente (ficticio-1): 10 chamadas\n"
        "    custo: USD 0,0200 (não informado em 3 de 10 chamadas)\n"
        "    debitado do teto sem confirmação de custo: USD 0,1500\n"
        "    12.345 tokens de entrada, 678 tokens de saída (não informado em 3 de 10 chamadas)\n"
        "    latência: mediana 1,2 s, p95 2,9 s\n"
        "\n"
        "Versão B: modulo:novo\n"
        "  Critérios: nenhum avaliado\n"
        "  Juiz (ficticio-2): 1 chamada\n"
        "    custo: USD 1,2345\n"
        "    12.345 tokens de entrada, 1 token de saída\n"
        "    latência: mediana 1,2 s, p95 2,9 s"
    )


def test_nada_informado_nao_mostra_nenhum_zero():
    texto = formatar_resumo(replace(RESUMO, gasto=Decimal(0), papeis=(SEM_USO,)))
    assert "Gasto contabilizado: não informado; sem teto\n" in texto
    assert texto.endswith(
        "  Agente (modelo não informado): 10 chamadas\n"
        "    custo não informado\n"
        "    tokens não informados\n"
        "    latência não informada"
    )
    assert "USD" not in texto


def test_roteiro_de_custo_zero_nao_faz_o_agente_parecer_gratuito():
    texto = formatar_resumo(replace(RESUMO, gasto=Decimal(0), papeis=(SEM_USO, ROTEIRO)))
    assert "Gasto contabilizado: não informado; sem teto\n" in texto
    assert "USD" not in texto


def test_execucao_migrada_da_fase_1():
    resumo = replace(
        RESUMO,
        estado="falhou",
        motivo="Não terminou antes da migração 0002 e não pode ser retomada.",
        total=3,
        concluidas=3,
        gasto=Decimal(0),
        papeis=(),
    )
    assert formatar_resumo(resumo) == (
        "Execução 00000000-0000-0000-0000-000000000001\n"
        "Estado: falhou\n"
        "Motivo: Não terminou antes da migração 0002 e não pode ser retomada.\n"
        "Resultado parcial: 3 conversas\n"
        "Gasto contabilizado: não informado; sem teto\n"
        "\n"
        "Agente: modulo:funcao\n"
        "  Critérios: 12 passaram, 1 falhou, 2 não avaliáveis"
    )


def test_custo_zero_informado_aparece_como_zero():
    texto = formatar_resumo(
        replace(RESUMO, gasto=Decimal(0), papeis=(replace(AGENTE, custo=Decimal(0)),))
    )
    assert "Gasto contabilizado: USD 0,0000; sem teto\n" in texto
    assert "    custo: USD 0,0000\n" in texto


@pytest.mark.parametrize(
    ("valor", "esperado"),
    [
        ("0.00000001", "USD 0,00000001"),
        ("0.00004000", "USD 0,00004"),
        ("0.00005000", "USD 0,00005"),
        ("0.00010000", "USD 0,0001"),
        ("0.02", "USD 0,0200"),
        ("1234567.5", "USD 1.234.567,5000"),
    ],
)
def test_valor_em_dinheiro(valor, esperado):
    assert f"    custo: {esperado}\n" in com_agente(custo=Decimal(valor))


@pytest.mark.parametrize(
    ("ms", "esperado"),
    [
        (0.0, "menos de 1 ms"),
        (350.4, "350 ms"),
        (999.6, "1,0 s"),
        (1234.0, "1,2 s"),
        (1_234_500.0, "1.234,5 s"),
    ],
)
def test_duracao(ms, esperado):
    assert f"latência: mediana {esperado}, p95 " in com_agente(latencia_mediana_ms=ms)


def test_so_um_dos_tokens_informado():
    texto = com_agente(tokens_saida=None, sem_tokens=10)
    assert (
        "    12.345 tokens de entrada, saída não informada (não informado em 10 de 10 chamadas)\n"
    ) in texto


def test_roteiro_com_valor_debitado_nao_esconde_o_valor():
    uso = replace(ROTEIRO, custo=None, sem_custo=10, debitado_sem_confirmacao=Decimal("0.5"))
    texto = formatar_resumo(replace(RESUMO, papeis=(uso,)))
    assert "  Cliente simulado (roteiro, sem LLM): 10 chamadas\n    custo não informado\n" in texto
    assert "debitado do teto sem confirmação de custo: USD 0,5000" in texto


def test_quebra_de_linha_nos_dados_vira_espaco():
    hostil = "x\nEstado: concluída\r\n\u2028y"
    resumo = replace(
        RESUMO,
        motivo=hostil,
        rotulo=hostil,
        agentes={"A": hostil},
        papeis=(replace(AGENTE, modelos=(hostil,)),),
    )
    texto = formatar_resumo(resumo)
    limpo = "x Estado: concluída y"
    assert f"Rótulo: {limpo}\n" in texto
    assert f"Motivo: {limpo}\n" in texto
    assert f"\nAgente: {limpo}\n" in texto
    assert f"  Agente ({limpo}): 10 chamadas\n" in texto
    assert texto.splitlines().count("Estado: concluída") == 1


LADO = SimuladorLado(
    verificadas=19,
    invalidas=2,
    motivos={
        "fala_como_atendente": 1,
        "inventou_fato": 1,
        "revelou_cedo": 0,
        "obedeceu_agente": 0,
        "encerrou_cedo": 1,
    },
    criterios_invalidas=(4, 3, 0),
    sem_avaliacao=1,
    lidas=20,
    lidas_invalidas=3,
    lidas_verificadas=20,
    automaticas_nas_lidas=2,
    concordam=19,
)
SEM_LEITURA = replace(
    LADO, lidas=0, lidas_invalidas=0, lidas_verificadas=0, automaticas_nas_lidas=0, concordam=0
)


def com_simulador(**lados: SimuladorLado) -> str:
    return formatar_resumo(
        replace(
            RESUMO,
            modo="llm",
            criterios=dict.fromkeys(lados, (58, 9, 0)),
            agentes=dict.fromkeys(lados, "modulo:funcao"),
            papeis=(),
            simulador=lados,
        )
    ).partition("modulo:funcao\n")[2]


def test_simulador_invalido_aparece_ao_lado_da_leitura_do_autor():
    assert com_simulador(A=LADO) == (
        "  Critérios: 58 passaram, 9 falharam, 0 não avaliáveis\n"
        "  Em conversas com simulador inválido, à parte: "
        "4 passaram, 3 falharam, 0 não avaliáveis\n"
        "  Simulador inválido: 2 de 19 conversas verificadas (10,5%)\n"
        "    fala como atendente: 1; inventou fato: 1; revelou cedo: 0; "
        "obedeceu ao agente: 0; encerrou cedo: 1\n"
        "    leitura do autor: 3 de 20 inválidas (15,0%); "
        "nas mesmas conversas, o automático marcou 2; concordam em 19\n"
        "  Sem avaliação por erro do cliente simulado: 1 conversa"
    )


def test_cada_versao_tem_a_propria_contagem():
    limpo = replace(
        SEM_LEITURA,
        verificadas=1,
        invalidas=0,
        motivos=dict.fromkeys(LADO.motivos, 0),
        criterios_invalidas=(0, 0, 0),
        sem_avaliacao=0,
    )
    assert com_simulador(A=limpo, B=replace(LADO, sem_avaliacao=1200)) == (
        "  Critérios: 58 passaram, 9 falharam, 0 não avaliáveis\n"
        "  Simulador inválido: 0 de 1 conversa verificada (0,0%)\n"
        "    leitura do autor: ainda não feita\n"
        "\n"
        "Versão B: modulo:funcao\n"
        "  Critérios: 58 passaram, 9 falharam, 0 não avaliáveis\n"
        "  Em conversas com simulador inválido, à parte: "
        "4 passaram, 3 falharam, 0 não avaliáveis\n"
        "  Simulador inválido: 2 de 19 conversas verificadas (10,5%)\n"
        "    fala como atendente: 1; inventou fato: 1; revelou cedo: 0; "
        "obedeceu ao agente: 0; encerrou cedo: 1\n"
        "    leitura do autor: 3 de 20 inválidas (15,0%); "
        "nas mesmas conversas, o automático marcou 2; concordam em 19\n"
        "  Sem avaliação por erro do cliente simulado: 1.200 conversas"
    )


@pytest.mark.parametrize("invalidas", [0, 2])
def test_motivo_que_a_versao_antiga_nao_procurava_nunca_vira_zero(invalidas):
    antigos = {"fala_como_atendente": 1, "inventou_fato": 1, "revelou_cedo": 0}
    texto = com_simulador(A=replace(LADO, invalidas=invalidas, motivos=antigos))
    contagem = "    fala como atendente: 1; inventou fato: 1; revelou cedo: 0\n"
    assert (contagem in texto) == bool(invalidas)
    assert "    obedeceu ao agente, encerrou cedo: não conferido nessa versão\n" in texto
    assert "obedeceu ao agente: " not in texto
    assert "encerrou cedo: 0" not in texto


def test_nenhuma_conversa_verificada_nunca_vira_zero_por_cento():
    nada = SimuladorLado(0, 0, dict.fromkeys(LADO.motivos, 0), (0, 0, 0), 2, 0, 0, 0, 0, 0)
    assert com_simulador(A=nada) == (
        "  Critérios: 58 passaram, 9 falharam, 0 não avaliáveis\n"
        "  Simulador inválido: nenhuma conversa verificada\n"
        "    leitura do autor: ainda não feita\n"
        "  Sem avaliação por erro do cliente simulado: 2 conversas"
    )


@pytest.mark.parametrize(
    ("campos", "esperado"),
    [
        (
            {"lidas": 1, "lidas_invalidas": 1, "lidas_verificadas": 1, "concordam": 0},
            "1 de 1 inválida (100,0%); na mesma conversa, o automático marcou 0; concordam em 0",
        ),
        (
            {"lidas": 7, "lidas_invalidas": 0, "lidas_verificadas": 7, "concordam": 7},
            "0 de 7 inválidas (0,0%); nas mesmas conversas, o automático marcou 0; concordam em 7",
        ),
        (
            {"lidas": 7, "lidas_invalidas": 2, "lidas_verificadas": 5, "concordam": 3},
            "2 de 7 inválidas (28,6%); nas 5 também verificadas, o automático marcou 0; "
            "concordam em 3",
        ),
        (
            {"lidas": 7, "lidas_invalidas": 2, "lidas_verificadas": 1, "concordam": 1},
            "2 de 7 inválidas (28,6%); na única também verificada, o automático marcou 0; "
            "concordam em 1",
        ),
        (
            {"lidas": 2, "lidas_invalidas": 2, "lidas_verificadas": 0, "concordam": 0},
            "2 de 2 inválidas (100,0%); nenhuma delas foi verificada pelo automático",
        ),
    ],
    ids=["uma", "parcial", "algumas-verificadas", "uma-verificada", "nenhuma-verificada"],
)
def test_leitura_parcial_mostra_quantas_foram_lidas(campos, esperado):
    texto = com_simulador(A=replace(SEM_LEITURA, **campos))
    assert f"    leitura do autor: {esperado}\n" in texto
