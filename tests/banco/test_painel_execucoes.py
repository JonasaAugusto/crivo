"""Lista, progresso e página da execução, no painel de verdade. Tudo é fictício."""

import re
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser

import pytest
from sqlalchemy import Engine, event, select, text
from sqlalchemy.orm import Session

from crivo.avisos import AVISO, AVISO_LLM, AVISO_ROTEIRO
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import Chamada, Conversa, Execucao, Tarefa, Turno, Veredito
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import Cenario

INICIO = datetime(2026, 1, 10, 15, tzinfo=UTC)
CENARIO = Cenario.model_validate(
    {
        "id": "pedido",
        "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
        "objetivo": "Pedir dois x-salada.",
        "limite_turnos": 10,
        "criterios": [{"id": "respondeu", "tipo": "texto", "contem": "ok"}],
    }
)
HOSTIL = (
    "<script>alert(1)</script><img src=x onerror=alert(2)> \"a\" 'b' {{ 7*7 }}\x1b[31m\u202efim"
)
A_E_B = {"A": ("passou",), "B": ("falhou",)}


@pytest.fixture
def banco(banco_proprio: str) -> Iterator[Engine]:
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


@pytest.fixture
def endereco(painel, banco) -> Iterator[str]:
    with painel(banco) as aberto:
        yield aberto


def gravar(
    motor: Engine,
    *,
    vereditos: dict[str, tuple[str, ...]] | None = None,
    modo: str = "simulado",
    estado: str = "concluida",
    repeticoes: int = 2,
    feitas: int | None = None,
    criada_em: datetime = INICIO,
    agente: str = "modulo:",
    rotulo: str | None = None,
    motivo: str | None = None,
    sinais: list | None = None,
    chamada: dict | None = None,
) -> uuid.UUID:
    """`vereditos` diz os lados e o resultado de cada critério, igual em todas as conversas."""
    vereditos = vereditos or {"A": ("passou",)}
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, CENARIO)
        execucao = criar_execucao(
            sessao,
            lados={lado: DadosLado(f"{agente}{lado.lower()}") for lado in vereditos},
            rotulo=rotulo,
            semente=1,
            repeticoes=repeticoes,
            modo=modo,
            simulador={"modelo": "ficticio-1"} if modo == "llm" else None,
        )
        execucao.criada_em, execucao.estado, execucao.motivo = criada_em, estado, motivo
        vagas = [(lado, r) for r in range(1, repeticoes + 1) for lado in vereditos]
        for ordem, (lado, repeticao) in enumerate(vagas):
            tarefa = Tarefa(
                execucao_id=execucao.id,
                cenario_versao_id=versao.id,
                lado=lado,
                repeticao=repeticao,
                ordem=ordem,
                semente=7,
                tentativa=1,
                estado="pendente",
            )
            sessao.add(tarefa)
            sessao.flush()
            if feitas is None or ordem < feitas:
                conversar(sessao, tarefa, vereditos[lado], sinais=sinais, chamada=chamada)
        return execucao.id


def conversar(sessao, tarefa, resultados=("passou",), *, quando=None, sinais=None, chamada=None):
    tarefa.estado = "concluida"
    sessao.add(
        Conversa(
            tarefa_id=tarefa.id,
            execucao_id=tarefa.execucao_id,
            cenario_versao_id=tarefa.cenario_versao_id,
            ordem=tarefa.ordem,
            semente=7,
            tentativa=1,
            encerramento="satisfeito",
            simulador_invalido=sinais,
            criada_em=quando or INICIO + timedelta(seconds=tarefa.ordem + 1),
            turnos=[Turno(ordem=0, papel="agente", texto="FALA-GRAVADA", chamadas=[])],
            vereditos=[
                Veredito(
                    criterio_id=f"c{i}",
                    tipo="texto",
                    avaliador_versao="texto-1",
                    resultado=resultado,
                    evidencia="EVIDENCIA-GRAVADA",
                )
                for i, resultado in enumerate(resultados)
            ],
        )
    )
    if chamada is not None:
        campos = {"tentativa": 1, "papel": "agente", "turno": 1, "estado": "concluida"} | chamada
        sessao.add(
            Chamada(execucao_id=tarefa.execucao_id, tarefa_id=tarefa.id, lado=tarefa.lado, **campos)
        )


def mais_uma(motor: Engine, id_: uuid.UUID, *, terminar: bool = False) -> None:
    with Session(motor) as sessao, sessao.begin():
        tarefa = sessao.scalars(
            select(Tarefa).where(Tarefa.execucao_id == id_, Tarefa.estado == "pendente").limit(1)
        ).one()
        conversar(sessao, tarefa, quando=datetime.now(UTC))
        if terminar:
            sessao.get_one(Execucao, id_).estado = "concluida"


class Resposta:
    def __init__(self, resposta) -> None:
        self.status = resposta.status
        self.cabecalhos = resposta.headers
        self.html = resposta.read().decode("utf-8")
        leitor = _Leitor()
        leitor.feed(self.html)
        self.etiquetas = leitor.etiquetas
        self.texto = " ".join(" ".join(leitor.textos).split())

    def atributos(self, id_: str) -> dict:
        (achado,) = [a for _, a in self.etiquetas if a.get("id") == id_]
        return achado

    @property
    def links(self) -> list[str]:
        return [a["href"] for nome, a in self.etiquetas if nome == "a"]


class _Leitor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.etiquetas: list[tuple[str, dict]] = []
        self.textos: list[str] = []

    def handle_starttag(self, nome, atributos):
        self.etiquetas.append((nome, dict(atributos)))

    def handle_data(self, dados):
        self.textos.append(dados)


def abrir(endereco: str, caminho: str, *, htmx: bool = False) -> Resposta:
    pedido = urllib.request.Request(  # noqa: S310
        endereco + caminho, headers={"HX-Request": "true"} if htmx else {}
    )
    try:
        with urllib.request.urlopen(pedido, timeout=20) as resposta:  # noqa: S310
            return Resposta(resposta)
    except urllib.error.HTTPError as erro:
        with erro:
            return Resposta(erro)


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


RESULTADO = ("passaram", "passou", "falharam", "falhou", "avaliáve", "nao_avaliavel", "critério")


def sem_resultado(resposta: Resposta) -> bool:
    html = resposta.html.lower()
    return not [palavra for palavra in RESULTADO if palavra in html]


def test_lista_vazia_mostra_o_primeiro_comando(endereco):
    resposta = abrir(endereco, "/")
    assert resposta.status == 200
    assert "Nenhuma execução neste banco" in resposta.texto
    assert "uv run crivo rodar" in resposta.texto
    assert "hx-trigger" not in resposta.html
    assert '<aside class="aviso"' not in resposta.html


def test_lista_mostra_o_que_existe_e_nenhum_resultado(endereco, banco):
    pronta = gravar(banco, vereditos=A_E_B, rotulo="cardápio novo")
    agora = datetime.now(UTC)
    anda = gravar(banco, modo="llm", estado="rodando", repeticoes=1500, feitas=3, criada_em=agora)
    resposta = abrir(endereco, "/")
    assert resposta.texto.index(f"Execução {str(anda)[:8]}") < resposta.texto.index("cardápio novo")
    for parte in (
        INICIO.astimezone().strftime("%d/%m/%Y às %H:%M"),
        "modulo:a",
        "modulo:b",
        "Cliente: roteiro, sem LLM · simulada",
        "Cliente: LLM",
        "Concluída",
        "4 de 4 conversas",
        "Rodando",
        "3 de 1.500 conversas",
        "não medem qualidade de LLM",
    ):
        assert parte in resposta.texto, parte
    assert {f"/execucoes/{pronta}", f"/execucoes/{anda}"} <= set(resposta.links)
    assert sem_resultado(resposta)
    # A barra é só da que não terminou.
    assert [a["value"] for nome, a in resposta.etiquetas if nome == "progress"] == ["3"]


def test_lista_so_pergunta_enquanto_alguma_roda(endereco, banco):
    gravar(banco)
    assert "hx-get" not in abrir(endereco, "/").html
    parada = gravar(banco, estado="rodando", feitas=1)
    assert abrir(endereco, "/").atributos("linhas")["hx-trigger"] == "every 30s"
    anda = gravar(banco, estado="rodando", feitas=0, criada_em=datetime.now(UTC))
    linhas = abrir(endereco, "/").atributos("linhas")
    assert (linhas["hx-get"], linhas["hx-trigger"]) == ("/lista?pagina=1", "every 5s")
    trecho = abrir(endereco, "/lista?pagina=1", htmx=True)
    assert "<html" not in trecho.html
    assert trecho.atributos("linhas") == linhas
    # O foco do teclado volta para o mesmo link depois da troca.
    assert trecho.atributos(f"e-{anda}")["href"] == f"/execucoes/{anda}"
    with Session(banco) as sessao, sessao.begin():
        for id_ in (parada, anda):
            sessao.get_one(Execucao, id_).estado = "interrompida"
    assert "hx-get" not in abrir(endereco, "/lista?pagina=1", htmx=True).html


def test_paginas_da_lista(endereco, banco):
    for _ in range(51):
        gravar(banco, repeticoes=1)
    primeira, segunda = abrir(endereco, "/"), abrir(endereco, "/?pagina=2")
    assert "/?pagina=2" in primeira.links
    assert "/?pagina=1" in segunda.links
    assert "/?pagina=3" not in segunda.links
    for fora in ("3", "0", "-1", "9" * 40, "abc", "%3Cb%3E"):
        for caminho in ("/", "/lista"):
            assert abrir(endereco, f"{caminho}?pagina={fora}").status == 404, fora


@pytest.mark.parametrize("fim", ["", "/progresso"])
@pytest.mark.parametrize("id_", ["abc", "%3Cb%3E", str(uuid.UUID(int=5))])
def test_id_que_nao_existe(endereco, id_, fim):
    resposta = abrir(endereco, f"/execucoes/{id_}{fim}")
    assert resposta.status == 404
    assert "Página não encontrada" in resposta.texto


def test_progresso_anda_e_para_de_perguntar(endereco, banco):
    id_ = gravar(banco, vereditos=A_E_B, estado="rodando", feitas=2, criada_em=datetime.now(UTC))
    with Session(banco) as sessao, sessao.begin():
        for conversa in sessao.scalars(select(Conversa)):
            conversa.criada_em = datetime.now(UTC)
    inteira = abrir(endereco, f"/execucoes/{id_}")
    assert ("div", {"aria-live": "polite"}) in inteira.etiquetas
    regiao = inteira.atributos("andamento")
    assert (regiao["hx-trigger"], regiao["hx-swap"]) == ("every 2s", "outerHTML")
    assert "Resultado parcial: 2 de 4 conversas" in inteira.texto
    assert "Pares completos: 1 de 2" in inteira.texto
    assert sem_resultado(inteira)
    # Nada mudou: nem corpo, nem as contas do resumo.
    with consultas(banco) as vistas:
        igual = abrir(endereco, regiao["hx-get"], htmx=True)
    assert (igual.status, igual.html) == (204, "")
    assert len(vistas) == 4
    assert "veredito" not in "".join(vistas)

    mais_uma(banco, id_)
    andou = abrir(endereco, regiao["hx-get"], htmx=True)
    assert andou.status == 200
    assert "Resultado parcial: 3 de 4 conversas" in andou.texto
    assert andou.atributos("andamento")["hx-get"] != regiao["hx-get"]
    assert sem_resultado(andou)

    mais_uma(banco, id_, terminar=True)
    fim = abrir(endereco, andou.atributos("andamento")["hx-get"], htmx=True)
    assert "hx-" not in fim.html
    assert "Concluída" in fim.texto
    assert fim.links == [f"/execucoes/{id_}"]
    assert sem_resultado(fim)


def test_sem_avanco_nao_afirma_que_parou(endereco, banco):
    id_ = gravar(banco, estado="rodando", feitas=1)
    resposta = abrir(endereco, f"/execucoes/{id_}")
    desde = (INICIO + timedelta(seconds=1)).astimezone().strftime("%H:%M de %d/%m/%Y")
    assert f"Sem avanço desde {desde}; o processo pode ter parado." in resposta.texto
    assert f"crivo retomar {id_}" in resposta.texto
    # Continua perguntando, mais devagar: pode ser retomada.
    assert resposta.atributos("andamento")["hx-trigger"] == "every 30s"
    # Hoje, só a hora; e quatro minutos ainda não é nada.
    agora = datetime.now(UTC)
    for minutos, avisa in ((4, False), (6, True)):
        nova = gravar(
            banco, estado="rodando", feitas=0, criada_em=agora - timedelta(minutes=minutos)
        )
        assert ("Sem avanço desde" in abrir(endereco, f"/execucoes/{nova}").texto) is avisa


@pytest.mark.parametrize("estado", ["interrompida", "pausada_por_teto", "falhou"])
def test_parada_mostra_motivo_e_comando(endereco, banco, estado):
    id_ = gravar(banco, estado=estado, feitas=1, motivo="O agente fictício caiu.")
    for caminho in (f"/execucoes/{id_}", f"/execucoes/{id_}/progresso"):
        resposta = abrir(endereco, caminho)
        assert "Motivo: O agente fictício caiu." in resposta.texto
        comando = f"uv run crivo retomar {id_}"
        assert comando in resposta.texto
        assert (f"{comando} --teto VALOR" in resposta.texto) is (estado == "pausada_por_teto")
        assert "hx-trigger" not in resposta.html
        # O painel não inicia nem retoma nada.
        assert not [nome for nome, _ in resposta.etiquetas if nome in ("form", "button")]


def test_banco_cai_e_volta(painel, banco, servidor):
    id_ = gravar(banco, estado="rodando", feitas=1)
    administrador = servidor.execution_options(isolation_level="AUTOCOMMIT")
    nome = banco.url.database
    with painel(banco) as endereco:
        regiao = abrir(endereco, f"/execucoes/{id_}").atributos("andamento")
        with administrador.connect() as conexao:
            conexao.execute(text(f'ALTER DATABASE "{nome}" ALLOW_CONNECTIONS false'))
            conexao.execute(
                text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :n"),
                {"n": nome},
            )
        for _ in range(3):
            for caminho in (regiao["hx-get"], "/lista?pagina=1"):
                caiu = abrir(endereco, caminho, htmx=True)
                # Só o recado troca; o andamento e quem pergunta ficam na tela.
                assert caiu.status == 200
                assert caiu.cabecalhos["HX-Retarget"] == "#queda"
                assert "O banco não respondeu." in caiu.texto
                assert nome not in caiu.html
        assert abrir(endereco, regiao["hx-get"]).status == 503
        assert abrir(endereco, "/").status == 503
        with administrador.connect() as conexao:
            conexao.execute(text(f'ALTER DATABASE "{nome}" ALLOW_CONNECTIONS true'))
        # Com o recado na tela, a resposta vem inteira mesmo sem novidade, e o tira.
        voltou = abrir(endereco, regiao["hx-get"] + "&queda=1", htmx=True)
        assert (voltou.status, voltou.cabecalhos["HX-Retarget"]) == (200, None)
        assert voltou.atributos("andamento") == regiao
        assert "O banco não respondeu" not in voltou.texto
        assert abrir(endereco, "/").status == 200


def test_texto_de_fora_aparece_como_texto(endereco, banco):
    campos = {"agente": HOSTIL, "rotulo": HOSTIL, "motivo": HOSTIL}
    parada = gravar(banco, estado="interrompida", feitas=1, vereditos=A_E_B, **campos)
    pronta = gravar(banco, vereditos=A_E_B, **campos, chamada={"modelo": HOSTIL})
    normal = gravar(banco, vereditos=A_E_B)
    esperado = {nome for nome, _ in abrir(endereco, f"/execucoes/{normal}").etiquetas} | {
        "ol",
        "li",
        "progress",
        "pre",
        "code",
        "b",
    }
    for caminho in ("/", f"/execucoes/{parada}", f"/execucoes/{pronta}"):
        resposta = abrir(endereco, caminho)
        assert "<script>alert(1)</script><img src=x onerror=alert(2)>" in resposta.texto
        assert {nome for nome, _ in resposta.etiquetas} <= esperado
        assert len([nome for nome, _ in resposta.etiquetas if nome == "script"]) == 1
        assert not [a for _, a in resposta.etiquetas if any(n.startswith("on") for n in a)]
        assert not re.search("[\x1b\u202e]", resposta.html)
        assert "{{ 7*7 }}" in resposta.texto


@pytest.mark.parametrize(
    ("campos", "aviso"),
    [
        ({}, AVISO),
        ({"agente": "openai http://127.0.0.1:9/v1 "}, AVISO_ROTEIRO),
        ({"modo": "llm"}, AVISO_LLM),
    ],
)
def test_aviso_fixo(endereco, banco, campos, aviso):
    id_ = gravar(banco, **campos)
    faixa = abrir(endereco, f"/execucoes/{id_}").html.split("<main")[0]
    assert aviso in faixa
    assert ("não medem qualidade de LLM" in abrir(endereco, "/").html) is (aviso == AVISO)
