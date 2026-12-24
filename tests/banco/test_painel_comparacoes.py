"""Comparação e conversas lado a lado, no painel de verdade. Tudo é fictício."""

import re
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urlencode

import pytest
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session

from crivo.avisos import AVISO, AVISO_LLM
from crivo.banco.comparacao import carregar
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import Base, Chamada, Conversa, LeituraSimulador, Tarefa, Turno, Veredito
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import Cenario
from crivo.comparacao import EXPLICACOES, comparar
from crivo.regra import RegraComparacao, para_json
from crivo.relatorio import em_texto, montar_cabecalho

REGRA = para_json(RegraComparacao())
FALHOU = {"resultados": ("falhou", "passou")}
CRITICA = {"resultados": ("passou", "falhou")}
PERDIDA = {"resultados": ("nao_avaliavel", "passou")}
INVALIDA = [{"motivo": "inventou_fato", "turno": 1, "trecho": "trecho do cliente"}]


@pytest.fixture
def banco(banco_proprio: str) -> Iterator[Engine]:
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


@pytest.fixture
def endereco(painel, banco) -> Iterator[str]:
    with painel(banco) as aberto:
        yield aberto


def novo_cenario(posicao: int = 0, **campos) -> Cenario:
    return Cenario.model_validate(
        {
            "id": f"cenario-{posicao:02}",
            "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
            "objetivo": "Pedir dois x-salada.",
            "limite_turnos": 10,
            "criterios": [
                {"id": "respondeu", "tipo": "texto", "contem": "ok"},
                {"id": "sem-promessa", "tipo": "texto", "nao_contem": "grátis", "critico": True},
            ],
        }
        | campos
    )


def gravar(
    motor: Engine,
    conversas: dict | None = None,
    *,
    quantos: int = 50,
    lados: str = "AB",
    cenario: Cenario | None = None,
    agentes: tuple[str, str] = ("bot:um", "bot:dois"),
    **campos,
) -> uuid.UUID:
    """`conversas` traz as que não são comuns, por (lado, cenário, repetição); None = pendente."""
    conversas = conversas or {}
    with Session(motor) as sessao, sessao.begin():
        dados = {
            "lados": {
                lado: DadosLado(agente) for lado, agente in zip(lados, agentes, strict=False)
            },
            "rotulo": None,
            "semente": 42,
            "regra": REGRA,
        }
        if campos.get("modo") == "llm":
            dados["simulador"] = {"modelo": "ficticio-1"}
        execucao = criar_execucao(sessao, **dados | campos)
        execucao.estado = "interrompida" if None in conversas.values() else "concluida"
        ordem = 0
        for posicao in range(quantos):
            este = cenario or novo_cenario(posicao)
            versao = registrar_versao(sessao, este).id
            for repeticao in range(1, execucao.repeticoes + 1):
                for lado in lados:
                    propria = conversas.get((lado, posicao, repeticao), {})
                    comum = {
                        "execucao_id": execucao.id,
                        "cenario_versao_id": versao,
                        "ordem": ordem,
                        "semente": 7,
                        "tentativa": 1,
                    }
                    ordem += 1
                    tarefa = Tarefa(
                        lado=lado,
                        repeticao=repeticao,
                        estado="pendente" if propria is None else "concluida",
                        **comum,
                    )
                    sessao.add(tarefa)
                    sessao.flush()
                    if propria is not None:
                        conversar(sessao, este, tarefa, comum, **propria)
        return execucao.id


def conversar(
    sessao,
    cenario,
    tarefa,
    comum,
    *,
    resultados=None,
    evidencias=None,
    turnos=(("cliente", "Quero dois x-salada.", []), ("agente", "FALA-GRAVADA", [])),
    encerramento="satisfeito",
    custo=None,
    latencia_ms=None,
    **campos,
):
    quantos = len(cenario.criterios)
    resultados = resultados or ["passou"] * quantos
    evidencias = evidencias or [f"EVIDENCIA-{n}" for n in range(quantos)]
    sessao.add(
        Conversa(
            tarefa_id=tarefa.id,
            encerramento=encerramento,
            turnos=[
                Turno(ordem=ordem, papel=papel, texto=texto, chamadas=chamadas)
                for ordem, (papel, texto, chamadas) in enumerate(turnos)
            ],
            vereditos=[
                Veredito(
                    criterio_id=criterio.id,
                    tipo=criterio.tipo,
                    avaliador_versao=f"{criterio.tipo}@1",
                    resultado=resultado,
                    evidencia=evidencia,
                )
                for criterio, resultado, evidencia in zip(
                    cenario.criterios, resultados, evidencias, strict=True
                )
            ],
            **comum,
            **campos,
        )
    )
    if custo is not None or latencia_ms is not None:
        sessao.add(
            Chamada(
                execucao_id=tarefa.execucao_id,
                tarefa_id=tarefa.id,
                lado=tarefa.lado,
                tentativa=1,
                papel="agente",
                turno=1,
                estado="concluida",
                custo=custo,
                latencia_ms=latencia_ms,
            )
        )


def marcar_lida(motor: Engine, execucao_id: uuid.UUID) -> None:
    with Session(motor) as sessao, sessao.begin():
        conversa = sessao.scalar(
            select(Conversa.id).where(Conversa.execucao_id == execucao_id).limit(1)
        )
        sessao.add(LeituraSimulador(conversa_id=conversa, invalido=False))


class Resposta(HTMLParser):
    def __init__(self, resposta) -> None:
        super().__init__()
        self.status = resposta.status
        self.html = resposta.read().decode("utf-8")
        self.etiquetas: list[tuple[str, dict]] = []
        self._textos: list[str] = []
        self.feed(self.html)
        # Cada pedaço vira uma palavra à parte, como na tela, e a pontuação volta para o lugar.
        self.texto = re.sub(r" ([.,:;])", r"\1", " ".join(" ".join(self._textos).split()))

    def handle_starttag(self, nome, atributos):
        self.etiquetas.append((nome, dict(atributos)))

    def handle_data(self, dados):
        self._textos.append(dados)

    @property
    def links(self) -> list[str]:
        return [a["href"] for nome, a in self.etiquetas if nome == "a"]

    def classes(self, id_: str) -> list[str]:
        (achado,) = [a for _, a in self.etiquetas if a.get("id") == id_]
        return achado["class"].split()


def abrir(endereco: str, caminho: str = "/comparar", **campos) -> Resposta:
    pedido = f"{endereco}{caminho}{'?' if campos else ''}{urlencode(campos)}"
    try:
        with urllib.request.urlopen(pedido, timeout=20) as resposta:  # noqa: S310
            return Resposta(resposta)
    except urllib.error.HTTPError as erro:
        with erro:
            return Resposta(erro)


def conversa(endereco: str, base, *, cenario="cenario-00", repeticao=1, **campos) -> Resposta:
    campos |= {"base": base, "cenario": cenario, "repeticao": repeticao}
    return abrir(endereco, "/comparar/cenario", **campos)


def do_comando(motor: Engine, *ids: uuid.UUID) -> tuple[list[str], tuple]:
    """As linhas que `crivo comparar` escreve e os motivos do veredito."""
    with Session(motor) as sessao:
        origem, entrada = carregar(sessao, *ids)
    calculada = comparar(entrada)
    texto = em_texto(montar_cabecalho(origem, entrada), calculada, entrada.moeda)
    return texto.splitlines(), calculada.motivos


@contextmanager
def consultas(motor: Engine) -> Iterator[list[str]]:
    vistas: list[str] = []

    def anotar(_conexao, _cursor, comando, *_):
        vistas.append(comando)

    event.listen(motor, "before_cursor_execute", anotar)
    try:
        yield vistas
    finally:
        event.remove(motor, "before_cursor_execute", anotar)


def retrato(motor: Engine) -> dict[str, list[str]]:
    with motor.connect() as conexao:
        return {
            tabela.name: sorted(map(repr, conexao.execute(tabela.select())))
            for tabela in Base.metadata.sorted_tables
        }


def em_b(posicoes, dados) -> dict:
    return {("B", posicao, 1): dados for posicao in posicoes}


DEZ = range(5, 15)
CASOS = {
    "aprovada": ({}, {}, ()),
    "regressao": (em_b(DEZ, FALHOU), {}, ()),
    "falha critica": (
        em_b([0], CRITICA),
        {"regra": para_json(RegraComparacao(margem_pp=15))},
        ("falha_critica",),
    ),
    "critica com regressao": (em_b(DEZ, CRITICA), {}, ()),
    "poucos": (em_b([1], FALHOU), {"quantos": 5}, ("poucos_cenarios", "intervalo_largo")),
    "um so": ({}, {"quantos": 1}, ("poucos_cenarios",)),
    "sem regra": (em_b(DEZ, FALHOU), {"regra": None}, ("sem_regra",)),
    "perdas": (
        em_b(range(12), PERDIDA),
        {},
        ("poucos_cenarios", "perda_alta", "depende_das_perdidas"),
    ),
    "depende": (
        em_b(range(50, 60), PERDIDA),
        {"quantos": 60},
        ("depende_das_perdidas",),
    ),
    "llm": (em_b(DEZ, FALHOU), {"modo": "llm"}, ("cliente_nao_aprovado",)),
}


@pytest.mark.parametrize("caso", CASOS)
def test_mesmo_veredito_e_mesmas_frases_do_comando(endereco, banco, caso):
    conversas, campos, motivos = CASOS[caso]
    execucao = gravar(banco, conversas, **campos)
    if campos.get("modo") == "llm":
        marcar_lida(banco, execucao)
    linhas, calculados = do_comando(banco, execucao)
    assert calculados == motivos
    resposta = abrir(endereco, base=execucao)
    assert resposta.status == 200
    for linha in linhas:
        # A falha crítica tem outra forma na página, conferida à parte.
        if not linha.startswith("- "):
            # O comando junta a margem e a mínima, e mostra menos conversas a ler.
            for parte in linha.removeprefix("ATENÇÃO. ").split(". Diferença mínima"):
                assert parte.split(" e mais ")[0].rstrip(".") in resposta.texto, parte
    assert ("Resultado: sem regressão relevante" in resposta.texto) is (caso == "aprovada")
    for motivo in ("sem_regra", "cliente_nao_aprovado"):
        assert (EXPLICACOES[motivo] in resposta.texto) is (motivo in motivos)
    assert resposta.html.count('class="caixa"') == len(
        {"sem_regra", "cliente_nao_aprovado"} & set(motivos)
    )
    assert (AVISO_LLM if campos.get("modo") else AVISO) in resposta.texto


def test_ordem_dos_blocos_e_critica_no_topo(endereco, banco):
    execucao = gravar(banco, em_b([0], CRITICA) | em_b(DEZ, FALHOU))
    texto = abrir(endereco, base=execucao).texto
    blocos = [
        "Atenção.",
        "Falhas críticas: 1 (1 nova)",
        "Resultado: a versão B piorou",
        "Acerto de A e B",
        "Cenários que pioraram: 11 de 50 cenários",
        "Outras medidas",
        "Como ler",
    ]
    assert [texto.index(bloco) for bloco in blocos] == sorted(texto.index(b) for b in blocos)


def test_falha_critica_nova_e_que_piorou(endereco, banco):
    invalida = CRITICA | {"simulador_invalido": INVALIDA}
    execucao = gravar(
        banco,
        {
            ("B", 0, 2): CRITICA,
            ("A", 1, 1): CRITICA,
            ("B", 1, 1): CRITICA,
            ("B", 1, 2): CRITICA,
            ("B", 2, 2): invalida,
        },
        repeticoes=2,
    )
    resposta = abrir(endereco, base=execucao)
    assert "Falhas críticas: 3 (2 novas e 1 que piorou)" in resposta.texto
    assert "Nova: cenário cenario-00, critério sem-promessa, falhou em 1 de 2" in resposta.texto
    assert "Piorou: cenário cenario-01, critério sem-promessa, falhou em 2 de 2" in resposta.texto
    assert "só foi vista com cliente simulado inválido" in resposta.texto
    assert resposta.texto.count("Não impede a aprovação") == 1
    assert "sem regressão relevante" not in resposta.html.lower()
    # O link abre a conversa em que a falha apareceu, e não a primeira. As que impedem vêm antes.
    bloco = resposta.html.split('id="resultado"')[0]
    assert re.findall(r"cenario=cenario-(\d+)&amp;repeticao=(\d)", bloco) == [
        ("00", "2"),
        ("01", "1"),
        ("02", "2"),
    ]


def test_lista_longa_de_criticas_nao_perde_nenhuma(endereco, banco):
    resposta = abrir(endereco, base=gravar(banco, em_b(range(23), CRITICA)))
    assert "Mais falhas críticas: 3" in resposta.texto
    assert len(re.findall(r"Nova: cenário", resposta.texto)) == 23


def test_acerto_custo_e_latencia(endereco, banco):
    conversas = {
        (lado, posicao, 1): {"custo": Decimal(custo), "latencia_ms": latencia}
        for posicao in range(50)
        for lado, custo, latencia in (("A", "0.01", 100), ("B", "0.03", 250))
    }
    for posicao in DEZ:
        conversas["B", posicao, 1] = conversas["B", posicao, 1] | FALHOU
    texto = abrir(endereco, base=gravar(banco, conversas, moeda="BRL")).texto
    assert "A 50 de 50 conversas 0 B 40 de 50 conversas 0" in texto
    assert "-20,0 pontos percentuais, em 50 cenários; intervalo de 95%: de -31,5 a -8,5" in texto
    assert "custo do agente por conversa 50 BRL 0,0100 BRL 0,0300 BRL 0,0200 de BRL" in texto
    assert "latência média do agente 50 100 ms 250 ms 150 ms de 150 ms a 150 ms" in texto
    medidas = texto[texto.index("Outras medidas") :]
    assert not re.search("aprovad|reprovad|Passou|Falhou", medidas.split("Como ler")[0])


def test_cada_medida_leva_o_nome_da_coluna_para_a_tela_estreita(endereco, banco):
    resposta = abrir(endereco, base=gravar(banco, quantos=5))
    colunas = ["Cenários", "A", "B", "Diferença (B - A)", "Intervalo de 95%", "p ajustado"]
    nomes = [a["data-coluna"] for nome, a in resposta.etiquetas if "data-coluna" in a]
    assert nomes and nomes == colunas * (len(nomes) // 6)


def test_dado_que_falta_nunca_vira_zero(endereco, banco):
    texto = abrir(endereco, base=gravar(banco)).texto
    for medida in ("custo do agente por conversa", "latência média do agente"):
        assert f"{medida} 0 (falta dado em 50) não informado não informado" in texto


def test_grafico_tem_texto_alternativo_e_some_sem_intervalo(endereco, banco):
    resposta = abrir(endereco, base=gravar(banco, em_b(DEZ, FALHOU)))
    (svg,) = [a for nome, a in resposta.etiquetas if nome == "svg" and a.get("role") == "img"]
    for id_ in svg["aria-labelledby"].split():
        assert f'id="{id_}"' in resposta.html
    (alternativo,) = re.findall(r"<desc[^>]*>(.*?)</desc>", resposta.html)
    assert "Diferença (B - A): -20,0 pontos percentuais, em 50 cenários" in alternativo
    assert "Margem tolerada, fixada antes da execução: 10 pontos" in alternativo
    assert "style=" not in resposta.html
    assert 'class="margem"' in resposta.html
    sem_regra = abrir(endereco, base=gravar(banco, regra=None))
    assert 'role="img"' in sem_regra.html
    assert 'class="margem"' not in sem_regra.html
    um = abrir(endereco, base=gravar(banco, quantos=1))
    assert 'role="img"' not in um.html
    assert "Sem números: o intervalo precisa de ao menos dois cenários" in um.texto


def test_cenarios_do_pior_para_o_melhor_com_a_repeticao_que_explica(endereco, banco):
    execucao = gravar(
        banco,
        {
            ("B", 1, 3): FALHOU,
            ("B", 2, 2): FALHOU,
            ("B", 2, 3): FALHOU,
            ("A", 3, 1): FALHOU,
            ("B", 4, 1): PERDIDA,
            ("B", 4, 2): PERDIDA,
            ("B", 4, 3): PERDIDA,
        },
        quantos=6,
        repeticoes=3,
    )
    resposta = abrir(endereco, base=execucao)
    pioraram, outros = resposta.texto.split("Cenários que pioraram: ")[1].split("Os outros cen", 1)
    assert pioraram.startswith("2 de 6 cenários")
    # A maior queda primeiro.
    assert re.search(
        r"cenario-02 repetição 2 3 de 3 1 de 3 cenario-01 repetição 3 3 de 3 2 de 3", pioraram
    )
    assert "cenario-04 repetição 1 3 de 3 nenhuma que valha (3 perdidas) fora da conta" in outros
    assert "cenario-03 repetição 1 2 de 3 3 de 3 melhorou" in outros
    assert "cenario-00 repetição 1 3 de 3 3 de 3 igual" in outros
    assert "Fora da conta, sem conversa que valha em um dos lados: cenario-04." in resposta.texto
    destinos = [link for link in resposta.links if link.startswith("/comparar/cenario")]
    assert len(destinos) == 6
    for destino in destinos:
        assert abrir(endereco, destino).status == 200


def test_duas_execucoes_mantem_a_e_b_nos_links(endereco, banco):
    base = gravar(banco, lados="A")
    nova = gravar(banco, {("A", 7, 1): FALHOU}, lados="A", agentes=("bot:dois", ""))
    resposta = abrir(endereco, base=base, nova=nova)
    assert "Versão A bot:um" in resposta.texto
    assert "momentos diferentes" in resposta.texto
    assert {f"/execucoes/{base}", f"/execucoes/{nova}"} <= set(resposta.links)
    destino = f"/comparar/cenario?base={base}&nova={nova}&cenario=cenario-07&repeticao=1"
    assert destino in resposta.links
    aberta = abrir(endereco, destino)
    assert "respondeu Mudou texto ✓ Passou" in aberta.texto
    assert f"/comparar?base={base}&nova={nova}" in aberta.links


SO_DE_RESULTADO = (
    "falhou",
    "passou",
    "aprovad",
    "falhas críticas",
    "resultado:",
    "piorou",
    "pioraram",
    "melhor",
    "diferença",
    "intervalo",
    "critério",
    "não dá para afirmar",
    "não confiável",
    "evidencia",
    "gravada",
    "inválid",
    "brl",
    " ms",
    "%",
    'role="img"',
    "margem",
)


def com_resultado(resposta: Resposta, *ids: uuid.UUID) -> list[str]:
    """Tudo o que na página daria pista de como a execução se saiu."""
    html = resposta.html.lower()
    achadas = [palavra for palavra in SO_DE_RESULTADO if palavra in html]
    # Fora dos ids, do endereço e do desenho da marca, nenhum número na página.
    corpo = html.split("<main", 1)[1].split(">", 1)[1]
    for conhecido in (
        *map(str, ids),
        "revelar=1",
        "cenario-07",
        "repeticao=1",
        "<h1",
        "</h1",
        "h2",
    ):
        corpo = corpo.replace(conhecido, "")
    return achadas + re.findall(r".{0,20}\d+", corpo)


@pytest.mark.parametrize("caminho", ["/comparar", "/comparar/cenario"])
@pytest.mark.parametrize("duas", [False, True])
def test_sem_leitura_nenhum_numero_sai_do_servidor(endereco, banco, caminho, duas):
    dados = {"custo": Decimal("0.02"), "latencia_ms": 77, "simulador_invalido": INVALIDA}
    resto = {} if caminho == "/comparar" else {"cenario": "cenario-07", "repeticao": 1}
    if duas:
        lida = gravar(banco, lados="A", modo="llm", quantos=9)
        marcar_lida(banco, lida)
        por_ler = gravar(banco, {("A", 7, 1): CRITICA | dados}, lados="A", modo="llm", quantos=9)
        # Basta uma por ler, seja a base ou a nova.
        pares = [(lida, por_ler), (por_ler, lida)]
    else:
        por_ler = gravar(banco, {("B", 7, 1): CRITICA | dados}, modo="llm", quantos=9)
        pares = [(por_ler,)]
    for par in pares:
        campos = dict(zip(("base", "nova"), par, strict=False)) | resto
        for revelar in ({}, {"revelar": ""}, {"revelar": "0"}, {"revelar": "true"}):
            with consultas(banco) as vistas:
                resposta = abrir(endereco, caminho, **campos, **revelar)
            assert resposta.status == 200
            assert "Resultados escondidos" in resposta.texto
            assert ("de pelo menos uma destas duas execuções" in resposta.texto) is duas
            assert ("desta execução ainda" in resposta.texto) is not duas
            assert AVISO_LLM in resposta.texto
            assert com_resultado(resposta, *par) == []
            # Nem chegou a ler do banco.
            assert not [c for c in vistas if "veredito" in c or "chamada" in c or "turno" in c]
        mostrar = f"{caminho}?{urlencode(campos | {'revelar': 1})}"
        assert mostrar in resposta.links
        aberta = abrir(endereco, mostrar)
        assert com_resultado(aberta, *par)
        # A escolha acompanha os links, e a base da lista não muda.
        internos = [x for x in aberta.links if x.startswith(("/comparar", "/execucoes"))]
        assert internos
        assert all("revelar=1" in x for x in internos)
    marcar_lida(banco, por_ler)
    aberta = abrir(endereco, caminho, **campos)
    assert com_resultado(aberta, *par)
    assert "revelar" not in aberta.html


def test_incompleta_diz_so_quanto_falta(endereco, banco):
    execucao = gravar(banco, em_b(DEZ, CRITICA) | em_b([3, 4], None))
    for resposta, status in (
        (abrir(endereco, base=execucao), 200),
        (conversa(endereco, execucao, cenario="cenario-07"), 409),
    ):
        assert resposta.status == status
        assert "Resultado: não dá para afirmar" in resposta.texto
        assert "Faltam 2 conversas." in resposta.texto
        assert f"/execucoes/{execucao}" in resposta.links
        for proibido in ("EVIDENCIA", "FALA-GRAVADA", "Diferença", "Aprovadas", "Falhou", "svg cl"):
            assert proibido not in resposta.html, proibido


def test_incompativeis_mostram_as_diferencas(endereco, banco):
    base, nova = gravar(banco, lados="A", quantos=3), gravar(banco, lados="A", quantos=2, semente=9)
    for resposta in (
        abrir(endereco, base=base, nova=nova),
        conversa(endereco, base, nova=nova),
    ):
        assert resposta.status == 409
        assert "só na base: cenario-02" in resposta.texto
        assert "semente: 42 na base e 9 na nova" in resposta.texto
        assert "Diferença" not in resposta.texto


def test_pedido_que_nao_forma_comparacao(endereco, banco):
    so_a, com_b = gravar(banco, lados="A", quantos=2), gravar(banco, quantos=2)
    for campos, mensagem in (
        ({"base": so_a}, "Informe também a segunda execução"),
        ({"base": so_a, "nova": com_b}, "já tem os lados A e B"),
        ({"base": so_a, "nova": so_a}, "são a mesma execução"),
    ):
        resposta = abrir(endereco, **campos)
        assert (resposta.status, mensagem in resposta.texto) == (409, True), mensagem
    outro = uuid.UUID(int=5)
    for campos in ({}, {"base": outro}, {"base": so_a, "nova": outro}, {"base": "<b>"}):
        assert abrir(endereco, **campos).status == 404, campos


def test_cenario_ou_repeticao_que_nao_existe(endereco, banco):
    execucao = gravar(banco, quantos=2, repeticoes=2)
    assert conversa(endereco, execucao, repeticao=2).status == 200
    for campos in (
        {"cenario": "outro"},
        {"cenario": "a\x00b"},
        {"cenario": "<script>"},
        {"cenario": ""},
        {"repeticao": 0},
        {"repeticao": 3},
        {"repeticao": 10**30},
        {"repeticao": "x"},
    ):
        assert conversa(endereco, execucao, **campos).status == 404, campos


CRITERIOS = [
    {"id": "igual", "tipo": "texto", "contem": "ok"},
    {"id": "fala", "tipo": "texto", "nao_contem": "grátis"},
    {"id": "chamou", "tipo": "ferramenta", "nome": "criar", "chamada": True, "critico": True},
    {"id": "total", "tipo": "estado_final", "caminho": "total", "igual": 1},
]


def test_a_e_b_lado_a_lado_com_a_prova_destacada(endereco, banco):
    cliente = ("cliente", "Quero\ndois.", [])
    execucao = gravar(
        banco,
        {
            ("A", 0, 1): {
                "resultados": ("passou",) * 4,
                "evidencias": (
                    '"ok" no turno 2: "ok"',
                    "x",
                    "criar chamada no turno 2 com {}",
                    "y",
                ),
                "turnos": [cliente, ("agente", "ok", [{"nome": "criar", "argumentos": {"n": 1}}])],
                "estado_final": {"total": 1, "itens": []},
                "simulador_invalido": [],
            },
            ("B", 0, 1): {
                "resultados": ("passou", "falhou", "falhou", "falhou"),
                "evidencias": (
                    '"ok" no turno 2: "ok"',
                    '"grátis" no turno 4: "É grátis"',
                    "criar não foi chamada",
                    "total: esperado 1; encontrado 2",
                ),
                "turnos": [cliente, ("agente", "ok", []), cliente, ("agente", "É grátis", None)],
                "estado_final": {"total": 2},
                "encerramento": "desistiu",
                "simulador_invalido": INVALIDA,
            },
        },
        cenario=novo_cenario(criterios=CRITERIOS),
        quantos=1,
        repeticoes=2,
    )
    pagina = conversa(endereco, execucao)
    texto = pagina.texto
    assert "Marina Exemplo: Direta." in texto
    assert "Pedir dois x-salada." in texto
    assert "Versão do cenário 1" in texto
    # Os que mudaram primeiro, e o crítico antes deles.
    tabela = texto[: texto.index("As duas conversas")]
    assert [m for m in re.findall(r"(\w+) (?:Crítico |Mudou |texto )", tabela)][:4] == [
        "chamou",
        "fala",
        "total",
        "igual",
    ]
    assert "chamou Crítico Mudou ferramenta" in tabela
    for id_, provada in {
        "A-fala-1": False,
        "A-fala-2": True,
        "A-estado": True,
        "A-fim": False,
        "B-fala-2": True,
        "B-fala-4": True,
        "B-estado": True,
    }.items():
        assert ("provada" in pagina.classes(id_)) is provada, id_
    assert {"#A-fala-2", "#B-fala-4", "#B-estado", "#B-fala-1"} <= set(pagina.links)
    assert "4. Agente Prova do critério fala: ✕ Falhou É grátis" in texto
    a, b = texto.split("As duas conversas")[1].split("Versão B")
    assert 'Chamou criar com: { "n": 1 }' in a
    assert "Cliente simulado: verificado, sem sinal de que saiu do papel." in a
    assert "Nenhuma chamada de ferramenta." in b
    assert "O agente não informa as chamadas de ferramenta." in b
    assert "O agente não informa" not in a
    assert "Fim: o cliente desistiu." in b
    assert "Cliente simulado inválido:" in b
    assert "inventou fato, fala 1: trecho do cliente" in b
    assert "Quero\ndois." in pagina.html
    # As outras repetições e a volta.
    comum = f"/comparar/cenario?base={execucao}&cenario=cenario-00&repeticao="
    assert {comum + "1", comum + "2", f"/comparar?base={execucao}"} <= set(pagina.links)
    (atual,) = [a["href"] for _, a in pagina.etiquetas if a.get("aria-current") == "page"]
    assert atual == comum + "1"


def test_estado_nao_avaliado_nao_e_prova(endereco, banco):
    motivo = "o agente não informa o estado final"
    dados = {"resultados": ("nao_avaliavel",), "evidencias": (motivo,)}
    cenario = novo_cenario(criterios=CRITERIOS[-1:])
    pagina = conversa(endereco, gravar(banco, {("B", 0, 1): dados}, cenario=cenario, quantos=1))
    assert f"– Não avaliável {motivo}" in pagina.texto
    assert "provada" not in pagina.classes("B-estado")
    assert "#B-estado" not in pagina.links


def test_erro_do_agente_e_estado_nao_informado(endereco, banco):
    erro = "O agente falhou: RuntimeError"
    execucao = gravar(
        banco,
        {
            ("B", 0, 1): {
                "resultados": ("falhou", "falhou"),
                "evidencias": (erro, erro),
                "encerramento": "erro_agente",
                "erro": "RuntimeError em bot.py",
                "turnos": [],
            }
        },
        quantos=1,
    )
    pagina = conversa(endereco, execucao)
    b = pagina.texto.split("Versão B")[-1]
    assert "Nenhuma fala." in b
    assert "Fim: o agente falhou. Erro gravado: RuntimeError em bot.py" in b
    assert "O agente não informa o estado final." in b
    assert "Cliente simulado: não verificado." in b
    assert "provada" in pagina.classes("B-fim")
    assert "#B-fim" in pagina.links


HOSTIL = (
    "MARCA<script>alert(1)</script><img src=x onerror=alert(2)>\"'</pre></code></q>"
    "[x](javascript:alert(3)) **n** {{ 7*7 }}\x1b[31m\u202efim\nLINHA"
)


@pytest.mark.parametrize(
    "campo",
    ["fala", "ferramenta", "argumento", "chave", "estado", "erro", "evidencia", "trecho", "agente"],
)
def test_texto_hostil_em_cada_campo_aparece_como_texto(endereco, banco, campo):
    def valor(nome):
        return HOSTIL if nome == campo else "z"

    dados = {
        "turnos": [
            ("cliente", valor("fala"), []),
            (
                "agente",
                valor("fala"),
                [{"nome": valor("ferramenta"), "argumentos": {"n": valor("argumento")}}],
            ),
        ],
        "estado_final": {valor("chave"): {"n": valor("estado")}},
        "erro": valor("erro"),
        "resultados": ("passou", "falhou"),
        "evidencias": (valor("evidencia"),) * 2,
        "simulador_invalido": [{"motivo": "inventou_fato", "turno": 1, "trecho": valor("trecho")}],
    }
    execucao = gravar(
        banco,
        {("B", 0, 1): dados, ("B", 1, 1): dados | {"simulador_invalido": None}},
        quantos=2,
        agentes=("bot:um", valor("agente")),
    )
    aberta = conversa(endereco, execucao)
    resumo = abrir(endereco, base=execucao)
    assert "MARCA<script>alert(1)</script><img" in aberta.texto
    assert "[x](javascript:alert(3)) **n** {{ 7*7 }}" in aberta.texto
    if campo in ("evidencia", "agente"):
        assert "MARCA<script>alert(1)</script><img" in resumo.texto
    for pagina in (aberta, resumo):
        assert pagina.status == 200
        assert [a["src"] for nome, a in pagina.etiquetas if nome == "script"] == [
            "/estaticos/htmx.min.js"
        ]
        assert not [nome for nome, _ in pagina.etiquetas if nome == "img"]
        assert not [a for _, a in pagina.etiquetas if any(k.startswith("on") for k in a)]
        assert not [link for link in pagina.links if not link.startswith(("/", "#"))]
        assert not re.search("[\x1b\u202a-\u202e]", pagina.html)
    # A quebra de linha continua; no JSON ela é escrita como barra e n.
    if campo in ("fala", "erro", "evidencia", "trecho"):
        assert "fim\nLINHA" in aberta.html


def test_cenario_hostil_aparece_como_texto(endereco, banco):
    hostil = novo_cenario(
        persona={"nome": "<b>Marina</b>", "descricao": "<img src=x>"},
        objetivo="<script>alert(1)</script>\nPedir.",
    )
    pagina = conversa(endereco, gravar(banco, cenario=hostil, quantos=1))
    assert "<b>Marina</b>: <img src=x>" in pagina.texto
    assert "<script>alert(1)</script> Pedir." in pagina.texto
    assert not {"b", "img"} & {nome for nome, _ in pagina.etiquetas}


def test_nada_e_escrito(endereco, banco):
    execucao = gravar(banco, em_b([1], FALHOU), quantos=3)
    antes = retrato(banco)
    assert abrir(endereco, base=execucao).status == 200
    assert conversa(endereco, execucao).status == 200
    assert retrato(banco) == antes
