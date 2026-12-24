import ast
import random
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import get_args

import pytest

from crivo import comparacao
from crivo.comparacao import (
    EXPLICACOES,
    CenarioComparado,
    Comparacao,
    ConversaAvaliada,
    CriterioAvaliado,
    Entrada,
    Motivo,
    cenarios_comparados,
    comparar,
)
from crivo.regra import RegraComparacao

RESULTADOS = {"P": "passou", "F": "falhou", "N": "nao_avaliavel"}
SITUACOES = {"I": "simulador_invalido", "E": "erro_simulador"}


def conversa(
    cenario: str, lado: str, repeticao: int, letra: str = "P", **campos
) -> ConversaAvaliada:
    """P passou, F falhou, N não avaliável, I cliente inválido, E erro do simulador."""
    resultado = "nao_avaliavel" if letra == "E" else RESULTADOS.get(letra, "passou")
    base = ConversaAvaliada(
        id=f"{cenario}-{lado}-{repeticao}",
        cenario=cenario,
        lado=lado,
        repeticao=repeticao,
        situacao=SITUACOES.get(letra, "valida"),
        criterios=(CriterioAvaliado("pedido", resultado, False, "evidência"),),
        custo=None,
        latencia_ms=None,
    )
    return replace(base, **campos)


def conjunto(*grupos: tuple[int, str, str]) -> list[ConversaAvaliada]:
    """Cada grupo é (quantos cenários, conversas de A, conversas de B), uma letra por conversa."""
    conversas, numero = [], 0
    for quantos, a, b in grupos:
        for _ in range(quantos):
            for lado, letras in (("A", a), ("B", b)):
                conversas += [
                    conversa(f"c{numero:03}", lado, i, letra) for i, letra in enumerate(letras)
                ]
            numero += 1
    return conversas


def entrada(conversas: list[ConversaAvaliada], **campos) -> Entrada:
    base = Entrada(
        regra=RegraComparacao(),
        simulado=False,
        moeda="USD",
        cliente_aprovado=True,
        total=len(conversas),
        conversas=tuple(conversas),
    )
    return replace(base, **campos)


def comparados(*grupos: tuple[int, str, str], **campos) -> Comparacao:
    return comparar(entrada(conjunto(*grupos), **campos))


IGUAIS = (50, "PPP", "PPP")
DEZ_INVERTIDOS = ((40, "PPP", "PPP"), (10, "PPP", "FFF"))


def test_dez_inversoes_em_cinquenta_sao_regressao():
    r = comparados(*DEZ_INVERTIDOS)
    assert (r.veredito, r.codigo, r.motivos, r.faltam) == ("regressao", 1, (), None)
    assert (r.principal.inferior, r.principal.superior) == pytest.approx((-0.315, -0.085), abs=5e-4)
    assert (r.lados["A"].taxa, r.lados["B"].taxa, r.principal.media) == (1, 0.8, -0.2)
    assert (r.lados["B"].conversas, r.lados["B"].aprovadas) == (150, 120)


def test_versoes_identicas_nao_tem_regressao_relevante():
    r = comparados(IGUAIS)
    assert (r.veredito, r.codigo, r.motivos) == ("sem_regressao_relevante", 0, ())
    assert r.principal.inferior == pytest.approx(-0.0711, abs=5e-5)


def test_margem_menor_deixa_as_identicas_sem_conclusao():
    r = comparados(IGUAIS, regra=RegraComparacao(margem_pp=5))
    # 1 - 0,025^(1/72) é o primeiro abaixo de 0,05: 72 cenários no total.
    assert (r.veredito, r.motivos, r.faltam) == ("inconclusivo", ("intervalo_largo",), 22)
    # O limite das idênticas é 7,1: 7 ainda não basta, 8 basta.
    assert comparados(IGUAIS, regra=RegraComparacao(margem_pp=7)).veredito == "inconclusivo"
    assert comparados(IGUAIS, regra=RegraComparacao(margem_pp=8)).codigo == 0


@pytest.mark.parametrize("mudaram", range(1, 10))
@pytest.mark.parametrize("piora", ["FFF", "PPF"])
def test_de_uma_a_nove_mudancas_com_piora_nunca_aprovam(mudaram, piora):
    for melhoraram in range(mudaram):
        r = comparados(
            (50 - mudaram, "PPP", "PPP"),
            (mudaram - melhoraram, "PPP", piora),
            (melhoraram, "FFF", "PPP"),
        )
        assert r.veredito != "sem_regressao_relevante"
        assert r.faltam is None or r.faltam > 0


def test_duas_inversoes_nao_concluem():
    r = comparados((48, "PPP", "PPP"), (2, "PPP", "FFF"))
    assert (r.veredito, r.codigo, r.motivos) == ("inconclusivo", 2, ("intervalo_largo",))
    assert r.faltam > 0


def test_faltam_nunca_e_zero_nem_negativo():
    # Queda de 14 pp com pouca variação: a conta, que supõe diferença zero, pede menos que os 200.
    r = comparados((176, "PPP", "PPP"), (24, "PPP", "FFF"))
    assert comparacao.cenarios_para_concluir(r.principal, 0.10) <= 200
    assert (r.principal.inferior < -0.10, r.veredito) == (True, "regressao")
    # Melhoras e pioras em equilíbrio, com média um pouco abaixo de zero.
    r = comparados((86, "PPP", "PPP"), (10, "FFF", "PPP"), (14, "PPP", "FFF"))
    assert (r.veredito, r.motivos) == ("inconclusivo", ("intervalo_largo",))
    assert comparacao.cenarios_para_concluir(r.principal, 0.10) > 110
    r = comparados((160, "PPP", "PPP"), (15, "FFF", "PPP"), (25, "PPP", "FFF"))
    assert comparacao.cenarios_para_concluir(r.principal, 0.10) <= 200
    assert (r.veredito, r.motivos, r.faltam) == ("inconclusivo", ("intervalo_largo",), None)


def test_minimo_de_cenarios():
    r = comparados((49, "PPP", "PPP"))
    assert (r.veredito, r.motivos, r.faltam) == ("inconclusivo", ("poucos_cenarios",), 1)
    assert r.principal.n == r.cenarios == 49
    r = comparados((20, "PPP", "FFF"))
    assert (r.codigo, r.motivos, r.faltam) == (2, ("poucos_cenarios",), 30)
    # Os dois motivos juntos: vale a maior das duas contas.
    r = comparados((49, "PPP", "PPP"), regra=RegraComparacao(margem_pp=5))
    assert (r.motivos, r.faltam) == (("poucos_cenarios", "intervalo_largo"), 23)


def test_repeticao_a_mais_nao_vira_cenario():
    r = comparados((30, "PPP", "PPP"), (20, "PPPPP", "PPPP"))
    assert (r.cenarios, r.principal.n, r.codigo) == (50, 50, 0)


def test_queda_detectavel_menor_que_a_margem_nao_e_relevante():
    r = comparados((190, "PPP", "PPP"), (10, "PPP", "FFF"))
    assert -0.10 < r.principal.inferior < r.principal.superior < 0
    assert (r.veredito, r.codigo) == ("sem_regressao_relevante", 0)


@pytest.mark.parametrize("letra", "NIE")
@pytest.mark.parametrize("lado", "AB")
def test_perda_de_vinte_por_cento_e_o_limite(letra, lado):
    def com_perdidas(quantas: int) -> Comparacao:
        # Cem conversas de cada lado, com as perdidas em cenários diferentes.
        perdida = ("P" + letra, "PP") if lado == "A" else ("PP", "P" + letra)
        return comparados((quantas, *perdida), (50 - quantas, "PP", "PP"))

    assert "perda_alta" not in com_perdidas(20).motivos
    r = com_perdidas(21)
    assert "perda_alta" in r.motivos
    assert (r.veredito, r.cenarios, r.principal.media) == ("inconclusivo", 50, 0)
    assert sum(r.lados[lado].perdidas.values()) == 21


def test_perdidas_que_mudam_a_conclusao():
    r = comparados((40, "PPP", "PPP"), (10, "PPP", "PNN"))
    assert (r.veredito, r.motivos) == ("inconclusivo", ("depende_das_perdidas",))
    assert (r.principal.media, r.faltam) == (0, None)
    assert r.contando_perdidas.superior < 0
    # Perda igual nos dois lados não muda nada.
    r = comparados((40, "PPP", "PPP"), (10, "PPN", "PPN"))
    assert (r.codigo, r.motivos) == (0, ())
    # Regressão clara continua regressão com uma perda a mais em B.
    r = comparados((40, "PPP", "PPP"), (9, "PPP", "FFF"), (1, "PPP", "FFN"))
    assert (r.codigo, r.motivos) == (1, ())


def test_falha_nao_salva_conversa_com_criterio_nao_avaliavel():
    criterios = (
        CriterioAvaliado("pedido", "falhou", False, ""),
        CriterioAvaliado("troco", "nao_avaliavel", False, ""),
    )
    r = comparar(entrada([replace(c, criterios=criterios) for c in conjunto((1, "P", "P"))]))
    assert r.lados["A"].perdidas["nao_avaliavel"] == 1
    assert (r.lados["A"].taxa, r.fora) == (None, ("c000",))


def test_cenario_sem_conversa_valida_em_um_lado_fica_fora():
    r = comparados((50, "PP", "PP"), (1, "PP", "NI"), (1, "PP", ""))
    assert (r.cenarios, r.fora) == (50, ("c050", "c051"))


@pytest.mark.parametrize(("grupos", "media"), [((IGUAIS,), 0), (DEZ_INVERTIDOS, -0.2)])
def test_cliente_nao_aprovado_mostra_os_numeros_e_nao_conclui(grupos, media):
    r = comparados(*grupos, cliente_aprovado=False)
    assert (r.veredito, r.codigo) == ("inconclusivo", 2)
    assert (r.motivos, r.faltam) == (("cliente_nao_aprovado",), None)
    assert (r.principal.media, r.lados["B"].taxa) == (media, 1 + media)


def test_execucao_sem_regra_mostra_os_numeros_e_nao_conclui():
    r = comparados(*DEZ_INVERTIDOS, regra=None)
    assert (r.veredito, r.motivos, r.faltam) == ("inconclusivo", ("sem_regra",), None)
    assert r.principal.media == -0.2
    assert "Sem regra" in EXPLICACOES["sem_regra"]


def test_execucao_incompleta_nao_mostra_numero():
    conversas = conjunto(*DEZ_INVERTIDOS)
    r = comparar(entrada(conversas, total=len(conversas) + 1))
    assert (r.veredito, r.motivos) == ("inconclusivo", ("incompleta",))
    assert (r.lados, r.cenarios, r.fora, r.faltam) == ({}, 0, (), None)
    assert (r.principal, r.contando_perdidas) == (None, None)
    r = comparar(entrada([], total=300, regra=None, cliente_aprovado=False))
    assert r.motivos == ("incompleta", "sem_regra", "cliente_nao_aprovado")


def test_agente_que_nunca_informa_o_estado():
    r = comparados((50, "NNN", "NNN"))
    assert (r.veredito, r.cenarios, len(r.fora)) == ("inconclusivo", 0, 50)
    assert (r.motivos, r.principal) == (("poucos_cenarios", "perda_alta"), None)
    assert (r.lados["A"].taxa, r.lados["A"].perdidas["nao_avaliavel"]) == (None, 150)


def test_todo_motivo_tem_explicacao():
    assert set(EXPLICACOES) == set(get_args(Motivo))


def test_ordem_das_conversas_nao_muda_nada():
    conversas = conjunto((30, "PPF", "PFN"), (20, "PIP", "FPE"), (3, "PPP", "NNN"))
    conversas = com_criterio(conversas, "c007", "B", {0, 1, 2})
    esperado = comparar(entrada(conversas))
    assert esperado.criticas[0].conversa == "c007-B-0"
    for semente in range(5):
        random.Random(semente).shuffle(conversas)  # noqa: S311
        assert comparar(entrada(conversas)) == esperado


@pytest.mark.parametrize(
    "extra",
    [
        conversa("c000", "A", 0),
        conversa("c000", "A", 9, id="c000-A-0"),
        conversa("c000", "C", 9),
        conversa("c000", "A", 9, situacao="talvez"),
        conversa("c000", "A", 9, criterios=()),
        conversa("c000", "A", 9, criterios=(CriterioAvaliado("outro", "passou", False, ""),)),
        conversa("c000", "A", 9, criterios=(CriterioAvaliado("pedido", "passou", True, ""),)),
        conversa("c000", "A", 9, criterios=(CriterioAvaliado("pedido", "talvez", False, ""),)),
        conversa("c000", "A", 9, criterios=(CriterioAvaliado("pedido", "passou", False, ""),) * 2),
    ],
)
def test_conversas_que_nao_formam_comparacao(extra):
    with pytest.raises(ValueError):
        comparar(entrada([*conjunto((2, "PP", "PP")), extra]))


@pytest.mark.parametrize("total", [0, 3])
def test_total_menor_que_as_conversas(total):
    with pytest.raises(ValueError):
        comparar(entrada(conjunto((1, "PP", "PP")), total=total))


def test_modulo_nao_importa_banco_rede_nem_relogio():
    arvore = ast.parse(Path(comparacao.__file__).read_text(encoding="utf-8"))
    modulos = {n.module for n in ast.walk(arvore) if isinstance(n, ast.ImportFrom)}
    assert not [n for n in ast.walk(arvore) if isinstance(n, ast.Import)]
    assert {m for m in modulos if m.startswith("crivo")} == {
        "crivo.contratos",
        "crivo.estatistica",
        "crivo.regra",
    }
    assert modulos <= {
        "collections",
        "collections.abc",
        "dataclasses",
        "decimal",
        "fractions",
        "typing",
        "crivo.contratos",
        "crivo.estatistica",
        "crivo.regra",
    }


def com_criterio(conversas, cenario, lado, repeticoes, resultado="falhou", **campos):
    """Acrescenta o critério crítico `endereco` ao cenário e o faz falhar onde se pede."""
    saida = []
    for c in conversas:
        if c.cenario == cenario:
            aqui = c.lado == lado and c.repeticao in repeticoes
            if not any(k.id == "endereco" for k in c.criterios):
                novo = CriterioAvaliado("endereco", "passou", True, "")
                c = replace(c, criterios=(*c.criterios, novo))
            if aqui:
                falha = CriterioAvaliado("endereco", resultado, True, f"rua {c.repeticao}")
                c = replace(c, criterios=(c.criterios[0], falha), **campos)
        saida.append(c)
    return saida


def test_uma_falha_critica_nova_impede_a_aprovacao():
    # Margem larga: uma piora em 50 cabe nela, e só a falha crítica impede a aprovação.
    regra = RegraComparacao(margem_pp=20)
    r = comparar(entrada(com_criterio(conjunto(IGUAIS), "c007", "B", {1, 2}), regra=regra))
    (falha,) = r.criticas
    assert (falha.cenario, falha.criterio, falha.conversa) == ("c007", "endereco", "c007-B-1")
    assert (falha.evidencia, falha.repeticoes, falha.situacao) == ("rua 1", 2, "valida")
    assert (falha.tipo, falha.impede) == ("nova", True)
    assert (r.veredito, r.codigo, r.motivos) == ("inconclusivo", 2, ("falha_critica",))
    assert r.explicacoes == ("Falha crítica nova ou que piorou: leia as conversas c007-B-1.",)
    assert (r.faltam, r.principal.inferior > -0.20) == (None, True)
    r = comparar(entrada(com_criterio(conjunto(IGUAIS), "c007", "B", ()), regra=regra))
    assert (r.criticas, r.codigo) == ((), 0)


def test_melhora_em_outros_cenarios_nao_esconde_a_falha_critica():
    conversas = com_criterio(
        conjunto((20, "PPP", "PPP"), (30, "FFF", "PPP")), "c007", "B", {0, 1, 2}
    )
    r = comparar(entrada(conversas))
    assert r.principal.media > 0.5
    assert [f.cenario for f in r.criticas] == ["c007"]
    assert (r.veredito, r.codigo, r.motivos) == ("inconclusivo", 2, ("falha_critica",))


def test_falha_critica_que_ja_existia_so_conta_se_piorou():
    regra = RegraComparacao(margem_pp=20)

    def com_falhas(em_a: set[int], em_b: set[int]) -> Comparacao:
        conversas = com_criterio(conjunto(IGUAIS), "c007", "A", em_a)
        return comparar(entrada(com_criterio(conversas, "c007", "B", em_b), regra=regra))

    for em_a, em_b in (({2}, {0}), ({0, 1}, {2}), ({2}, set())):
        r = com_falhas(em_a, em_b)
        assert (r.criticas, r.codigo) == ((), 0)
    r = com_falhas({2}, {0, 1})
    assert [(f.tipo, f.impede, f.repeticoes) for f in r.criticas] == [("piorou", True, 2)]
    assert (r.codigo, r.motivos) == (2, ("falha_critica",))
    # A de A em outro cenário não conta.
    conversas = com_criterio(conjunto(IGUAIS), "c007", "A", {2})
    r = comparar(entrada(com_criterio(conversas, "c008", "B", {0})))
    assert [(f.cenario, f.tipo) for f in r.criticas] == [("c008", "nova")]


def test_falha_critica_nao_cria_nem_desfaz_regressao():
    r = comparar(entrada(com_criterio(conjunto(*DEZ_INVERTIDOS), "c007", "B", {0, 1, 2})))
    assert (r.veredito, r.codigo, r.motivos, len(r.criticas)) == ("regressao", 1, (), 1)
    # Havendo outro motivo, a crítica vem primeiro.
    conversas = com_criterio(conjunto(*DEZ_INVERTIDOS), "c007", "B", {0})
    r = comparar(entrada(conversas, cliente_aprovado=False))
    assert (r.codigo, r.motivos) == (2, ("falha_critica", "cliente_nao_aprovado"))
    assert r.explicacoes[1] == EXPLICACOES["cliente_nao_aprovado"]


def test_varias_falhas_criticas_dizem_todas_as_conversas():
    conversas = com_criterio(conjunto(IGUAIS), "c007", "B", {1})
    conversas = com_criterio(conversas, "c003", "B", {0, 2})
    outro = CriterioAvaliado("alergia", "passou", True, "")
    conversas = [
        replace(
            c,
            criterios=(
                *c.criterios,
                replace(outro, resultado="falhou" if c.id == "c007-B-1" else "passou"),
            ),
        )
        for c in conversas
    ]
    r = comparar(entrada(conversas))
    assert [(f.cenario, f.criterio) for f in r.criticas] == [
        ("c003", "endereco"),
        ("c007", "alergia"),
        ("c007", "endereco"),
    ]
    assert r.motivos[0] == "falha_critica"
    # A conversa que falhou em dois critérios aparece uma vez.
    assert r.explicacoes[0].endswith("leia as conversas c003-B-0, c007-B-1.")


def test_falha_critica_sem_par_valido_aparece_e_nao_impede():
    # A nunca foi avaliado: não dá para dizer que passava.
    base = conjunto(IGUAIS)
    for situacao, resultado in (
        ("simulador_invalido", "passou"),
        ("erro_simulador", "nao_avaliavel"),
        ("valida", "nao_avaliavel"),
    ):
        perdido = com_criterio(base, "c007", "A", {0, 1, 2}, resultado, situacao=situacao)
        r = comparar(entrada(com_criterio(perdido, "c007", "B", {0})))
        assert [(f.tipo, f.impede) for f in r.criticas] == [("nova", False)]
        assert ("falha_critica" in r.motivos, r.fora) == (False, ("c007",))
        # Basta uma repetição válida de A para haver com o que comparar.
        parcial = com_criterio(base, "c007", "A", {0, 1}, resultado, situacao=situacao)
        r = comparar(entrada(com_criterio(parcial, "c007", "B", {0})))
        assert (r.criticas[0].impede, r.motivos[0]) == (True, "falha_critica")


def test_so_manda_ler_as_conversas_que_impedem():
    conversas = com_criterio(conjunto(IGUAIS), "c003", "B", {0}, situacao="simulador_invalido")
    r = comparar(entrada(com_criterio(conversas, "c007", "B", {0})))
    assert [f.impede for f in r.criticas] == [False, True]
    assert r.explicacoes[0].endswith("leia as conversas c007-B-0.")


def test_falha_critica_conta_mesmo_se_outro_criterio_nao_foi_avaliado():
    # A conversa se perde para a taxa, mas a falha crítica nela foi vista.
    conversas = com_criterio(conjunto((49, "PPP", "PPP"), (1, "PPP", "NPP")), "c049", "B", {0})
    r = comparar(entrada(conversas))
    assert r.lados["B"].perdidas["nao_avaliavel"] == 1
    assert (r.motivos[0], r.criticas[0].impede) == ("falha_critica", True)


def test_falha_critica_com_cliente_invalido_diz_a_situacao():
    invalida = {"situacao": "simulador_invalido"}
    base = conjunto(IGUAIS)
    so_invalida = com_criterio(base, "c007", "B", {0}, **invalida)
    (falha,) = comparar(entrada(so_invalida)).criticas
    assert (falha.conversa, falha.situacao) == ("c007-B-0", "simulador_invalido")
    # A culpa pode ser do cliente: aparece, mas não impede.
    r = comparar(entrada(so_invalida, regra=RegraComparacao(margem_pp=20)))
    assert (falha.impede, r.codigo, r.motivos) == (False, 0, ())
    # Havendo uma com cliente válido, é ela que se mostra.
    (falha,) = comparar(entrada(com_criterio(so_invalida, "c007", "B", {2}))).criticas
    assert (falha.conversa, falha.situacao, falha.repeticoes) == ("c007-B-2", "valida", 2)
    # A de A com cliente inválido só cobre a de B na mesma condição.
    em_a = com_criterio(base, "c007", "A", {0}, **invalida)
    assert comparar(entrada(com_criterio(em_a, "c007", "B", {0}, **invalida))).criticas == ()
    assert len(comparar(entrada(com_criterio(em_a, "c007", "B", {0}))).criticas) == 1


def test_critico_nao_avaliavel_ou_falha_comum_nao_e_falha_critica():
    conversas = com_criterio(conjunto(IGUAIS), "c007", "B", {0}, "nao_avaliavel")
    assert comparar(entrada(conversas)).criticas == ()
    assert comparados(*DEZ_INVERTIDOS).criticas == ()


def test_quando_as_falhas_criticas_sao_listadas():
    conversas = com_criterio(conjunto((3, "PP", "PP")), "c001", "B", {0})
    assert len(comparar(entrada(conversas)).criticas) == 1
    assert len(comparar(entrada(conversas, regra=None)).criticas) == 1
    assert comparar(entrada(conversas, total=13)).criticas == ()


def secundaria(r: Comparacao, nome: str):
    (achada,) = [s for s in r.secundarias if s.nome == nome]
    return achada


def com_criterios(quantos: int, **piores: int) -> list[ConversaAvaliada]:
    """Cada critério falha em B, e não em A, nos primeiros cenários que se pede."""
    return [
        replace(
            c,
            criterios=tuple(
                CriterioAvaliado(
                    nome,
                    "falhou" if c.lado == "B" and int(c.cenario[1:]) < n else "passou",
                    False,
                    "",
                )
                for nome, n in piores.items()
            ),
        )
        for c in conjunto((quantos, "P", "P"))
    ]


def test_secundarias_com_holm():
    # Seis, oito e nove pioras e nenhuma melhora: p = 2/2^6, 2/2^8 e 2/2^9.
    r = comparar(entrada(com_criterios(50, seis=6, oito=8, nove=9)))
    assert [s.nome for s in r.secundarias] == ["nove", "oito", "seis", "custo", "latencia"]
    assert [s.p for s in r.secundarias] == [2 / 2**9, 2 / 2**8, 2 / 2**6, None, None]
    # A família tem cinco métricas, porque custo e latência fazem parte do desenho.
    assert [s.p_holm for s in r.secundarias] == pytest.approx(
        [5 * 2 / 2**9, 4 * 2 / 2**8, 3 * 2 / 2**6, None, None]
    )
    seis = secundaria(r, "seis")
    assert (seis.unidade, seis.cenarios, seis.sem_dado) == ("pp", 50, 0)
    assert (seis.a, seis.b, seis.diferenca) == (1, 0.88, -0.12)
    assert seis.intervalo[0] < -0.12 < seis.intervalo[1] < 0


def test_ajuste_igual_ao_exemplo_da_estatistica(monkeypatch):
    # O exemplo do 04-01, conferido com p.adjust do R; as duas métricas a mais não têm dado.
    valores = iter([0.01, 0.04, 0.03, 0.005])
    monkeypatch.setattr(comparacao, "troca_de_sinais", lambda _: next(valores))
    r = comparar(entrada(com_criterios(50, a=1, b=1, c=1, d=1)))
    # Com seis na família: 0,01 x 5; 0,03 x 4; 0,04 x 3 não fica abaixo; 0,005 x 6.
    assert [s.p_holm for s in r.secundarias[:4]] == pytest.approx([0.05, 0.12, 0.12, 0.03])


def test_criterio_em_menos_de_seis_cenarios_fica_sem_p_e_fora_da_familia():
    def raro(cenarios: int) -> Comparacao:
        novo = CriterioAvaliado("raro", "falhou", False, "")
        return comparar(
            entrada(
                [
                    replace(
                        c,
                        criterios=(
                            *c.criterios,
                            replace(novo, resultado="passou" if c.lado == "A" else "falhou"),
                        ),
                    )
                    if int(c.cenario[1:]) < cenarios
                    else c
                    for c in com_criterios(50, comum=9)
                ]
            )
        )

    r = raro(5)
    assert (secundaria(r, "raro").p, secundaria(r, "raro").p_holm) == (None, None)
    assert (secundaria(r, "raro").cenarios, secundaria(r, "raro").diferenca) == (5, -1)
    assert secundaria(r, "comum").p_holm == pytest.approx(3 * 2 / 2**9)
    r = raro(6)
    assert (secundaria(r, "raro").p, secundaria(r, "comum").p_holm) == (2 / 2**6, 4 * 2 / 2**9)


def test_nenhuma_secundaria_muda_o_veredito():
    caros = [
        replace(
            c, custo=Decimal(1 if c.lado == "A" else 100), latencia_ms=1.0 if c.lado == "A" else 9e3
        )
        for c in conjunto(IGUAIS)
    ]
    r = comparar(entrada(caros))
    assert secundaria(r, "custo").p_holm < 0.001
    assert (r.veredito, r.codigo, r.motivos) == ("sem_regressao_relevante", 0, ())


def test_custo_desconhecido_nao_vira_zero():
    def com_custos(custo) -> Comparacao:
        return comparar(entrada([replace(c, custo=custo(c)) for c in conjunto((10, "PP", "PP"))]))

    def falta_um(c):
        if c.id == "c003-B-1":
            return None
        return Decimal("0.10") if c.lado == "A" else Decimal("0.30")

    s = secundaria(com_custos(falta_um), "custo")
    assert (s.unidade, s.cenarios, s.sem_dado) == ("moeda", 9, 1)
    assert (s.a, s.b, s.diferenca) == (0.1, 0.3, 0.2)
    s = secundaria(com_custos(lambda _: None), "custo")
    assert (s.cenarios, s.sem_dado) == (0, 10)
    assert (s.a, s.b, s.diferenca, s.intervalo, s.p, s.p_holm) == (None,) * 6
    s = secundaria(com_custos(lambda _: Decimal(0)), "custo")
    assert (s.cenarios, s.sem_dado, s.a, s.b, s.diferenca, s.p) == (10, 0, 0, 0, 0, 1)


def test_media_e_por_cenario_e_nao_por_conversa():
    # Médias 100 e 200 em um cenário com quatro repetições e em outro com uma.
    conversas = [
        replace(c, latencia_ms=100.0 if c.cenario == "c000" else 200.0)
        for c in conjunto((1, "PPPP", "PPPP"), (1, "P", "P"))
    ]
    s = secundaria(comparar(entrada(conversas)), "latencia")
    assert (s.unidade, s.a, s.b) == ("ms", 150, 150)


def test_secundaria_ignora_cliente_invalido_e_criterio_nao_avaliavel():
    conversas = [
        replace(c, latencia_ms=1e6 if c.situacao != "valida" else 100.0)
        for c in conjunto((7, "PP", "PP"), (1, "PF", "PN"), (1, "PP", "PI"), (1, "PP", "NN"))
    ]
    r = comparar(entrada(conversas))
    pedido = secundaria(r, "pedido")
    # O cenário com uma não avaliável fica na média, e o que só tem não avaliáveis sai.
    assert (pedido.cenarios, pedido.sem_dado) == (9, 2)
    assert (pedido.a, pedido.b) == pytest.approx((8.5 / 9, 1))
    assert (secundaria(r, "latencia").b, secundaria(r, "latencia").sem_dado) == (100, 0)


def test_quando_as_secundarias_aparecem():
    conversas = conjunto((3, "PP", "PP"))
    assert len(comparar(entrada(conversas, regra=None)).secundarias) == 3
    assert comparar(entrada(conversas, total=13)).secundarias == ()


def cenarios(*grupos: tuple[int, str, str], **campos) -> tuple[CenarioComparado, ...]:
    return cenarios_comparados(entrada(conjunto(*grupos), **campos))


def test_cenarios_do_pior_para_o_melhor():
    lidos = cenarios(
        (1, "PP", "PP"),  # c000
        (1, "FF", "PP"),
        (1, "PP", "PF"),
        (1, "PP", "II"),
        (2, "PP", "FF"),  # c004 e c005: empate
        (1, "FF", "PF"),
        (1, "EE", "FF"),
        (1, "FF", "FF"),
    )
    assert [(c.cenario, c.a, c.b, c.situacao) for c in lidos] == [
        ("c004", 1, 0, "piorou"),
        ("c005", 1, 0, "piorou"),
        ("c002", 1, 0.5, "piorou"),
        ("c003", 1, None, "fora"),
        ("c007", None, 0, "fora"),
        ("c006", 0, 0.5, "melhorou"),
        ("c001", 0, 1, "melhorou"),
        ("c000", 1, 1, "igual"),
        ("c008", 0, 0, "igual"),
    ]


def test_cenarios_batem_com_a_comparacao():
    sorteio = random.Random(5)  # noqa: S311
    for letras in ("PF", "PFINE"):
        for _ in range(30):
            grupos = [
                (1, "".join(sorteio.choices(letras, k=3)), "".join(sorteio.choices(letras, k=3)))
                for _ in range(20)
            ]
            conversas = conjunto(*grupos)
            r, lidos = comparar(entrada(conversas)), cenarios_comparados(entrada(conversas))
            contam = [c for c in lidos if c.situacao != "fora"]
            assert sum(c.b - c.a for c in contam) / len(contam) == pytest.approx(r.principal.media)
            assert sum(c.a for c in contam) / len(contam) == pytest.approx(r.lados["A"].taxa)
            assert sum(c.b for c in contam) / len(contam) == pytest.approx(r.lados["B"].taxa)
            assert len(contam) == r.cenarios
            assert tuple(c.cenario for c in lidos if c.situacao == "fora") == r.fora
            for c in contam:
                sinal = "piorou" if c.b < c.a else "melhorou" if c.b > c.a else "igual"
                assert c.situacao == sinal
            sorteio.shuffle(conversas)
            assert cenarios_comparados(entrada(conversas)) == lidos


@pytest.mark.parametrize(
    ("a", "b", "repeticao"),
    [
        ("PPP", "PFF", 1),
        ("FPP", "FPF", 2),  # a primeira falha de B também falhou em A
        ("FFP", "PFP", 1),  # B só falhou onde A também falhou
        ("PPP", "IPF", 2),  # a falha explica a queda; o cliente inválido, não
        ("PIP", "NFP", 1),  # sem A aprovada ao lado, ainda vale a falha
        ("FPP", "PNN", 1),  # só perdas: a primeira em que A foi aprovada
        ("PPP", "PPP", 0),
        ("FFF", "PPP", 0),
    ],
)
def test_repeticao_que_melhor_explica(a, b, repeticao):
    (lido,) = cenarios((1, a, b))
    assert lido.repeticao == repeticao


def test_cenarios_de_execucao_incompleta_ou_sem_regra():
    assert cenarios((3, "PP", "FF"), total=13) == ()
    assert len(cenarios((3, "PP", "FF"), regra=None)) == 3
    with pytest.raises(ValueError, match="Conversa repetida"):
        cenarios_comparados(entrada([conversa("c", "A", 1)] * 2))
