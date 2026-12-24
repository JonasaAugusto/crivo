"""As duas perguntas na mesma tela, por HTTP, no painel de verdade.

Conversas, nomes e respostas são fictícios. Quem responde aqui é o teste: o apelido é sempre
`sintetico-teste`, e o banco é apagado no fim.
"""

import http.client
import re
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

import pytest
from sqlalchemy import Engine, event, func, make_url, select, text, update
from sqlalchemy.orm import Session

from crivo.banco.conexao import criar_motor
from crivo.banco.julgamento import gravar as gravar_julgamento
from crivo.banco.modelos import (
    Conversa,
    LeituraSimulador,
    RodadaRotulo,
    RotuloHumano,
    Tarefa,
    Turno,
    Veredito,
)
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.banco.rotulagem import criar_rodada
from crivo.banco.rotulagem_par import criar_par
from crivo.cenarios import Cenario
from crivo.config_remota import ConfigJuiz
from crivo.juiz import CRITERIOS_JUIZ, Parecer
from crivo.llm import ParametrosLLM
from crivo.painel.rotulagem_par import _duracao

QUEM = "sintetico-teste"
CRITERIOS = tuple(CRITERIOS_JUIZ.values())
FALAS = (("cliente", "Quero dois x-salada."), ("agente", "Qual é o endereço?"))
HOSTIL = '<script>alert(1)</script><img src=x onerror=alert(2)> </textarea>"a" {{ 7*7 }}\u202efim'
CONFIG = ConfigJuiz("http://127.0.0.1:1/v1", ParametrosLLM("juiz-secreto", 1, 1))


@pytest.fixture
def banco(banco_proprio: str) -> Iterator[Engine]:
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


@pytest.fixture
def endereco(painel, banco) -> Iterator[str]:
    with painel(banco) as aberto:
        yield aberto


def montar(motor, conversas=2, *, falas=FALAS, nome="Marina Exemplo"):
    """Metade de cada versão, já julgada. O que a tela não pode mostrar traz "secreto"."""
    cenario = Cenario.model_validate(
        {
            "id": f"cenario-secreto-{uuid.uuid4().hex[:8]}",
            "persona": {"nome": nome, "descricao": "Direta."},
            "objetivo": "Pedir dois x-salada.",
            "limite_turnos": 10,
            "criterios": [{"id": "criterio-secreto", "tipo": "texto", "nao_contem": "grátis"}],
        }
    )
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, cenario).id
        lados = {
            lado: DadosLado(f"agente_secreto:{lado}", modelo=f"modelo-secreto-{lado}")
            for lado in "AB"
        }
        execucao = criar_execucao(sessao, lados=lados, rotulo="rotulo-secreto", semente=1)
        execucao.modo, execucao.simulador, execucao.estado = "llm", {}, "concluida"
        ids = []
        for ordem in range(conversas):
            comum = {
                "execucao_id": execucao.id,
                "cenario_versao_id": versao,
                "ordem": ordem,
                "semente": 7,
                "tentativa": 1,
            }
            tarefa = Tarefa(lado="AB"[ordem % 2], repeticao=ordem + 1, estado="concluida", **comum)
            sessao.add(tarefa)
            sessao.flush()
            conversa = Conversa(
                tarefa_id=tarefa.id,
                encerramento="satisfeito",
                turnos=[
                    Turno(ordem=i, papel=papel, texto=fala, chamadas=[])
                    for i, (papel, fala) in enumerate(falas)
                ],
                vereditos=[
                    Veredito(
                        criterio_id="criterio-secreto",
                        tipo="texto",
                        avaliador_versao="texto@secreto",
                        resultado="passou" if ordem % 2 else "falhou",
                        evidencia="evidencia-secreta",
                    )
                ],
                **comum,
            )
            sessao.add(conversa)
            sessao.flush()
            sessao.add(LeituraSimulador(conversa_id=conversa.id, invalido=False))
            for criterio in CRITERIOS:
                parecer = Parecer("falhou", "trecho-secreto", 2, None, None, 1, 1)
                opcoes = {"versao": "juiz@1-secreto", "config": CONFIG, "digest": "a" * 64}
                gravar_julgamento(sessao, conversa.id, criterio, parecer, **opcoes)
            ids.append(conversa.id)
        return execucao.id, ids


def novo_par(motor, conversas=2, **opcoes) -> str:
    """Cria a execução e o par, e devolve o endereço dele."""
    execucao, ids = montar(motor, conversas, **opcoes)
    with Session(motor) as sessao, sessao.begin():
        a, b = criar_par(sessao, execucao, criterios=CRITERIOS, anotador=QUEM, conversas=ids)
    return f"/rotular-par/{a}/{b}"


@dataclass
class Resposta:
    status: int
    cabecalhos: dict[str, str]
    html: str

    @property
    def destino(self) -> str:
        return self.cabecalhos["location"]

    @property
    def tudo(self) -> str:
        return f"{self.cabecalhos}\n{self.html}"


def pedir(endereco, caminho, campos=None, *, origem=None) -> Resposta:
    """Sem seguir redirecionamento. Com `campos`, é o formulário do próprio painel."""
    partes = urlsplit(endereco)
    conexao = http.client.HTTPConnection(partes.hostname, partes.port, timeout=30)
    try:
        if campos is None:
            conexao.request("GET", caminho)
        else:
            cabecalhos = {"Content-Type": "application/x-www-form-urlencoded"}
            if origem != "":
                cabecalhos["Origin"] = origem or endereco
            conexao.request("POST", caminho, urlencode(campos), cabecalhos)
        lida = conexao.getresponse()
        nomes = {nome.lower(): valor for nome, valor in lida.getheaders()}
        return Resposta(lida.status, nomes, lida.read().decode("utf-8"))
    finally:
        conexao.close()


@dataclass
class Tela(HTMLParser):
    """O que o navegador entenderia: textos, elementos e os valores do formulário."""

    html: str
    elementos: list[tuple[str, dict]] = field(default_factory=list)
    campos: dict[str, str] = field(default_factory=dict)
    texto: str = ""

    def __post_init__(self):
        super().__init__()
        self._textarea = None
        self.feed(self.html)

    def handle_starttag(self, nome, atributos):
        dados = dict(atributos)
        self.elementos.append((nome, dados))
        if nome == "input" and (dados.get("type") != "radio" or "checked" in dados):
            self.campos[dados["name"]] = dados.get("value", "")
        elif nome == "textarea":
            self._textarea = dados["name"]
            self.campos[self._textarea] = ""

    def handle_endtag(self, nome):
        if nome == "textarea":
            # O navegador engole a primeira quebra de linha.
            self.campos[self._textarea] = self.campos[self._textarea].removeprefix("\n")
            self._textarea = None

    def handle_data(self, dados):
        if self._textarea:
            self.campos[self._textarea] += dados
        else:
            self.texto += dados

    def todos(self, nome):
        return [dados for achado, dados in self.elementos if achado == nome]


def abrir(endereco, caminho) -> Tela:
    resposta = pedir(endereco, caminho)
    assert resposta.status == 200, resposta.html
    return Tela(resposta.html)


def marcar(primeira="passou", segunda="falhou", observacao="") -> dict[str, str]:
    return {"resposta1": primeira, "resposta2": segunda, "observacao": observacao}


def responder(endereco, caminho, *respostas) -> Resposta:
    """Abre a conversa e envia o formulário dela, como o navegador faria."""
    return pedir(endereco, caminho, abrir(endereco, caminho).campos | marcar(*respostas))


def gravados(motor) -> list[tuple]:
    """(ordem, critério, resultado, observação) de cada rótulo dado."""
    with Session(motor) as sessao:
        return [
            tuple(linha)
            for linha in sessao.execute(
                select(
                    RotuloHumano.ordem,
                    RodadaRotulo.criterio,
                    RotuloHumano.resultado,
                    RotuloHumano.observacao,
                )
                .join(RodadaRotulo, RodadaRotulo.id == RotuloHumano.rodada_id)
                .where(RotuloHumano.resultado.is_not(None))
                .order_by(RotuloHumano.ordem, RodadaRotulo.criterio.desc())
            )
        ]


def juntas(ordem, primeira, segunda, observacao=None) -> list[tuple]:
    return [
        (ordem, "respondeu-ao-pedido", primeira, observacao),
        (ordem, "foi-cordial", segunda, observacao),
    ]


@contextmanager
def fora_do_ar(servidor: Engine, motor: Engine) -> Iterator[None]:
    """O banco deste teste recusa conexão e derruba as abertas. Os outros continuam no ar."""
    nome = make_url(motor.url).database
    assert nome.startswith("crivo_teste_")
    with servidor.execution_options(isolation_level="AUTOCOMMIT").connect() as conexao:
        conexao.execute(text(f'ALTER DATABASE "{nome}" ALLOW_CONNECTIONS false'))
        conexao.execute(
            text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :nome"),
            {"nome": nome},
        )
        try:
            yield
        finally:
            conexao.execute(text(f'ALTER DATABASE "{nome}" ALLOW_CONNECTIONS true'))


# A rodada inteira


def test_cem_conversas_em_dois_momentos_sem_perder_nenhuma_nem_dar_pista(painel, banco):
    """Cem leituras, 200 rótulos. O painel é fechado no meio e aberto de novo."""
    par = novo_par(banco, 100)
    with Session(banco) as sessao:
        internos = [str(id_) for id_ in sessao.scalars(select(Conversa.id))]
        internos += [str(id_) for id_ in sessao.scalars(select(Conversa.execucao_id).distinct())]
    respostas = ("passou", "falhou", "nao_avaliavel")
    dadas = {n: (respostas[n % 3], respostas[n % 2]) for n in range(1, 101)}
    consultas: list[str] = []

    @event.listens_for(banco, "before_cursor_execute")
    def _anotar(_conexao, _cursor, comando, *_):
        consultas.append(comando)

    recebidas, telas, pausas, leituras = [], [], [], set()

    def ler_ate(endereco, ultima):
        """Segue os redirecionamentos, como o navegador, a partir do endereço do par."""
        caminho = par
        while True:
            consultas.clear()
            recebidas.append(resposta := pedir(endereco, caminho))
            if resposta.status == 303:
                caminho = resposta.destino
                continue
            assert resposta.status == 200
            if caminho == par:
                return "fim"
            if caminho.endswith("/pausa"):
                pausas.append(Tela(resposta.html).texto)
                caminho = par
                continue
            ordem = int(caminho.rsplit("/", 1)[1])
            if ordem > ultima:
                return ordem
            leituras.add(tuple(consultas))
            telas.append(resposta.html.replace(f"{par}/{ordem}", "ROTA"))
            campos = Tela(resposta.html).campos | marcar(*dadas[ordem])
            recebidas.append(envio := pedir(endereco, caminho, campos))
            assert envio.status == 303
            caminho = envio.destino

    with painel(banco) as endereco:
        assert ler_ate(endereco, 37) == 38
    assert len(gravados(banco)) == 74
    with painel(banco) as endereco:
        assert ler_ate(endereco, 100) == "fim"
        assert "Obrigado" in recebidas[-1].html
        recebidas += [pedir(endereco, f"{par}{c}") for c in ("/0", "/101", "/1", "/sair")]
    assert gravados(banco) == [linha for n, r in dadas.items() for linha in juntas(n, *r)]

    assert len(pausas) == 9  # a cada 10, menos no fim
    for numero, pausa in enumerate(pausas, 1):
        assert "Bloco terminado, pode parar aqui" in pausa
        assert f"Faltam {100 - numero * 10} conversas de 100" in pausa and "medido" in pausa

    proibidos = {
        "secret", "satisfeito", "evidencia", "evidência", "/comparar", "server-timing", "etag",
        "juiz", "veredito", "julg", *internos,
    }  # fmt: skip
    for resposta in recebidas:
        visivel = resposta.tudo.lower()
        assert not [valor for valor in proibidos if valor in visivel]
        assert not re.search(r"\b(vers[aã]o|lado|agente)\W{1,3}[ab]\b", visivel)
        assert not re.search(r"""["'>/=?&]\s*[AB]\s*["'<&]""", resposta.tudo)
    # As conversas são iguais: se algo além do número e do tempo mudasse, seria pista do lado.
    numeros = rf"onversa \d+ de|onversa anterior|{par}/\d+|<p class=\"apoio falta\">.*?</p>"
    assert len({re.sub(r"\s+", " ", re.sub(numeros, "", tela)) for tela in telas[1:]}) == 1
    # Mesmo trabalho para qualquer conversa: o tempo de resposta não depende da versão.
    (feitas,) = leituras
    assert not re.search(
        r"veredito|julgamento|tarefa|execucao_lado|leitura|chamada", " ".join(feitas)
    )


def test_a_tela_recebe_so_o_par_cego(endereco, banco, monkeypatch):
    recebido = {}

    def espiar(request, modelo, **dados):
        recebido.update(dados)
        return original(request, modelo, **dados)

    from crivo.painel import rotulagem_par

    original = rotulagem_par.pagina
    monkeypatch.setattr(rotulagem_par, "pagina", espiar)
    abrir(endereco, f"{novo_par(banco)}/1")
    assert type(recebido.pop("par")).__name__ == "ParCego"
    assert set(recebido) == {
        "status", "rota", "ordem", "perguntas", "marcadas", "observacao", "visto", "gravada",
        "erros", "conflito", "falta", "campos", "respostas", "limites",
    }  # fmt: skip


def test_mostra_a_conversa_e_as_duas_perguntas_sem_nada_marcado(endereco, banco):
    tela = abrir(endereco, f"{novo_par(banco)}/1")
    for esperado in (
        "Marina Exemplo", "Direta.", "Pedir dois x-salada.", *(fala for _, fala in FALAS),
        *(c.pergunta for c in CRITERIOS),
        "As conversas foram geradas para teste. Nenhum cliente é real.",
    ):  # fmt: skip
        assert esperado in tela.texto
    # Nenhuma resposta vem marcada: seria sugestão.
    assert tela.campos == {"visto": "sem-resposta", "observacao": ""}


def test_funciona_so_com_o_teclado_e_sem_javascript(endereco, banco):
    """Só controles nativos, na ordem da página: nenhuma tecla depende de script."""
    par = novo_par(banco)
    responder(endereco, f"{par}/1")
    for caminho in (f"{par}/1", f"{par}/2"):
        tela = abrir(endereco, caminho)
        radios = [(d["name"], d["value"]) for d in tela.todos("input") if d["type"] == "radio"]
        assert radios == [
            (campo, valor)
            for campo in ("resposta1", "resposta2")
            for valor in ("passou", "falhou", "nao_avaliavel")
        ]
        assert len(tela.todos("fieldset")) == len(tela.todos("legend")) == 2
        assert [d.get("type") for d in tela.todos("button")] == ["submit"]
        # O foco começa no título, e a parada seguinte já é a primeira resposta.
        ((nome, dados),) = [(n, d) for n, d in tela.elementos if "autofocus" in d]
        assert (nome, dados["tabindex"]) == ("h1", "-1")
        nomes = [n for n, _ in tela.elementos]
        parada = next(n for n in nomes[nomes.index("h1") :] if n in ("a", "input", "button"))
        assert parada == "input" and nomes.index("form") < nomes.index("nav", nomes.index("h1"))
        assert not [a for _, d in tela.elementos for a in d if a.startswith(("on", "hx-"))]
        assert [s["src"] for s in tela.todos("script")] == ["/estaticos/htmx.min.js"]


# As duas ou nenhuma


@pytest.mark.parametrize("falta", ["resposta1", "resposta2"])
@pytest.mark.parametrize("valor", [None, "", "talvez"])
def test_so_uma_resposta_volta_com_ela_marcada_e_pede_a_outra(endereco, banco, falta, valor):
    par = novo_par(banco)
    campos = {"visto": "sem-resposta"} | marcar("falhou", "falhou", "\n  Não perca isto.\nNem isto")
    dada = "resposta2" if falta == "resposta1" else "resposta1"
    del campos[falta]
    resposta = pedir(endereco, f"{par}/1", campos | ({} if valor is None else {falta: valor}))
    tela = Tela(resposta.html)
    assert resposta.status == 422 and gravados(banco) == []
    assert tela.texto.count("Falta responder a esta pergunta.") == 1
    assert f"erro-{falta}" in [d.get("id") for d in tela.todos("p")]
    assert tela.campos == campos and tela.campos[dada] == "falhou"
    assert [d["name"] for _, d in tela.elementos if "autofocus" in d] == [falta]
    assert pedir(endereco, f"{par}/1", tela.campos | {falta: "passou"}).status == 303
    assert len(gravados(banco)) == 2


def test_observacao_grande_demais_nao_grava_nada_e_continua_na_tela(endereco, banco):
    par = novo_par(banco)
    resposta = responder(endereco, f"{par}/1", "falhou", "passou", "é" * 1001)
    tela = Tela(resposta.html)
    assert resposta.status == 422 and "até 1000 caracteres" in tela.texto
    assert tela.campos == {"visto": "sem-resposta"} | marcar("falhou", "passou", "é" * 1001)
    assert gravados(banco) == []


def test_se_a_segunda_falha_no_banco_a_primeira_nao_fica(endereco, banco):
    par = novo_par(banco)
    segunda = par.rsplit("/", 1)[1]
    with banco.begin() as conexao:
        conexao.exec_driver_sql(
            "CREATE FUNCTION falhar() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'falha do teste' USING ERRCODE = '57P01'; END $$"
        )
        conexao.exec_driver_sql(
            "CREATE TRIGGER falhar BEFORE UPDATE ON rotulo_humano FOR EACH ROW "  # noqa: S608
            f"WHEN (OLD.rodada_id = '{segunda}') EXECUTE FUNCTION falhar()"
        )
    resposta = responder(endereco, f"{par}/1", "falhou", "falhou", "guarde")
    assert resposta.status == 503 and gravados(banco) == []
    assert Tela(resposta.html).campos == {"visto": "sem-resposta"} | marcar(
        "falhou", "falhou", "guarde"
    )


def test_clique_duplo_grava_uma_vez_e_leva_a_mesma_pagina(endereco, banco):
    par = novo_par(banco, 12)
    for ordem in range(1, 10):
        responder(endereco, f"{par}/{ordem}")
    campos = abrir(endereco, f"{par}/10").campos
    # Com dado pessoal: o que fica gravado é diferente do enviado, e ainda é o mesmo envio.
    campos |= marcar("falhou", "passou", "Ligar para (11) 91234-5678\r\namanhã")
    juntos = threading.Barrier(4)

    def enviar(_):
        juntos.wait(10)
        lida = pedir(endereco, f"{par}/10", campos)
        return lida.status, lida.destino

    with ThreadPoolExecutor(4) as grupo:
        # Também no fim do bloco: quem clicou duas vezes vê a pausa do mesmo jeito.
        assert set(grupo.map(enviar, range(4))) == {(303, f"{par}/pausa")}
    decima = gravados(banco)[-2:]
    assert decima == juntas(10, "falhou", "passou", decima[0][3])
    assert "91234" not in decima[0][3] and decima[0][3].endswith("\namanhã")


def test_tela_velha_nao_troca_nenhuma_das_duas_sem_avisar(endereco, banco):
    """Vale também para a volta do navegador a uma tela guardada de antes da resposta."""
    par = novo_par(banco)
    velha = abrir(endereco, f"{par}/1").campos
    responder(endereco, f"{par}/1", "passou", "nao_avaliavel", "da primeira aba")
    resposta = pedir(endereco, f"{par}/1", velha | marcar("passou", "falhou", "da segunda aba"))
    tela = Tela(resposta.html)
    antes = juntas(1, "passou", "nao_avaliavel", "da primeira aba")
    assert resposta.status == 409 and gravados(banco) == antes
    assert "Nada foi trocado." in tela.texto and "da primeira aba" in tela.texto
    assert "Pergunta 1: Sim, passou" in tela.texto
    assert "Pergunta 2: Não dá para avaliar" in tela.texto
    assert {n: tela.campos[n] for n in marcar()} == marcar("passou", "falhou", "da segunda aba")
    assert [d["href"] for d in tela.todos("a") if "autofocus" in d] == [par]
    # Mesmo incompleta, a tela velha avisa primeiro.
    assert pedir(endereco, f"{par}/1", velha | {"resposta1": "falhou"}).status == 409
    # Gravar de novo, já avisada, é a decisão da pessoa.
    assert pedir(endereco, f"{par}/1", tela.campos).status == 303
    assert gravados(banco) == juntas(1, "passou", "falhou", "da segunda aba")


def test_abas_ao_mesmo_tempo_uma_grava_inteira_e_as_outras_sao_avisadas(endereco, banco):
    par = novo_par(banco)
    velha = abrir(endereco, f"{par}/1").campos
    juntos = threading.Barrier(4)
    envios = [("passou", "falhou"), ("falhou", "passou"), ("passou", "passou"), ("falhou",) * 2]

    def enviar(respostas):
        juntos.wait(10)
        return respostas, pedir(endereco, f"{par}/1", velha | marcar(*respostas)).status

    with ThreadPoolExecutor(4) as grupo:
        saidas = dict(grupo.map(enviar, envios))
    assert sorted(saidas.values()) == [303, 409, 409, 409]
    (vencedora,) = [respostas for respostas, status in saidas.items() if status == 303]
    assert gravados(banco) == juntas(1, *vencedora)


def test_banco_cai_ao_responder_e_nada_some_da_tela(endereco, banco, servidor):
    par = novo_par(banco)
    campos = abrir(endereco, f"{par}/1").campos | marcar("falhou", "passou", f"Muito.\n{HOSTIL}")
    with fora_do_ar(servidor, banco):
        resposta = pedir(endereco, f"{par}/1", campos)
        # Com uma resposta só, também volta o que foi marcado.
        meia = pedir(endereco, f"{par}/1", {"visto": "sem-resposta", "resposta2": "falhou"})
        for caminho in (par, f"{par}/1", f"{par}/pausa"):
            assert pedir(endereco, caminho).status == 503
    tela = Tela(resposta.html)
    assert resposta.status == 503 and "O banco não respondeu" in tela.texto
    assert tela.campos == campos
    assert all(f"Sua resposta à pergunta {n} da conversa 1" in tela.texto for n in (1, 2))
    assert [f["action"] for f in tela.todos("form")] == [f"{par}/1"]
    assert not tela.todos("img") and len(tela.todos("script")) == 1
    assert meia.status == 503
    assert Tela(meia.html).campos == {
        "visto": "sem-resposta", "resposta2": "falhou", "observacao": "",
    }  # fmt: skip
    assert gravados(banco) == []
    assert pedir(endereco, f"{par}/1", tela.campos).status == 303
    assert [linha[2] for linha in gravados(banco)] == ["falhou", "passou"]


@pytest.mark.parametrize("origem", ["", "null", "http://site.exemplo", "http://127.0.0.1:1"])
def test_outro_site_nao_grava(endereco, banco, origem):
    par = novo_par(banco)
    campos = {"visto": "sem-resposta"} | marcar()
    assert pedir(endereco, f"{par}/1", campos, origem=origem).status == 403
    pedir(endereco, f"{par}/1?" + urlencode(campos))
    assert gravados(banco) == []


# Parar, voltar e trocar


def test_parar_na_setima_e_voltar_abre_a_oitava(endereco, banco):
    par = novo_par(banco, 9)
    for ordem in range(1, 8):
        responder(endereco, f"{par}/{ordem}")
    pausa = abrir(endereco, f"{par}/pausa")
    assert "Pode parar aqui" in pausa.texto and "Bloco terminado" not in pausa.texto
    assert "Faltam 2 conversas de 9" in pausa.texto
    assert pedir(endereco, par).destino == f"{par}/8"


def test_voltar_e_trocar_as_respostas(endereco, banco):
    par = novo_par(banco, 3)
    responder(endereco, f"{par}/1", "passou", "falhou", "primeira\nimpressão")
    responder(endereco, f"{par}/2")
    tela = abrir(endereco, f"{par}/1")
    assert {n: tela.campos[n] for n in marcar()} == marcar(
        "passou", "falhou", "primeira\nimpressão"
    )
    assert "Trocar respostas" in tela.texto
    troca = responder(endereco, f"{par}/1", "passou", "passou", "mudei de ideia")
    assert troca.status == 303 and pedir(endereco, troca.destino).destino == f"{par}/3"
    assert gravados(banco)[:2] == juntas(1, "passou", "passou", "mudei de ideia")


def test_resposta_dada_na_tela_de_uma_pergunta_aparece_e_nao_se_perde(endereco, banco):
    """As duas rodadas do par também abrem na tela antiga. Ali, só uma é respondida."""
    par = novo_par(banco)
    velha = abrir(endereco, f"{par}/1").campos
    segunda = par.rsplit("/", 1)[1]
    avulsa = {"visto": "sem-resposta", "resultado": "falhou", "observacao": "veio da outra tela"}
    assert pedir(endereco, f"/rotular/{segunda}/1", avulsa).status == 303
    assert pedir(endereco, f"{par}/1", velha | marcar()).status == 409
    assert pedir(endereco, par).destino == f"{par}/1"  # ainda falta uma
    tela = abrir(endereco, f"{par}/1")
    assert "resposta1" not in tela.campos and tela.campos["resposta2"] == "falhou"
    assert tela.campos["observacao"] == "veio da outra tela"
    assert pedir(endereco, f"{par}/1", tela.campos | {"resposta1": "passou"}).status == 303
    assert gravados(banco) == juntas(1, "passou", "falhou", "veio da outra tela")


def test_observacoes_diferentes_aparecem_as_duas(endereco, banco):
    par = novo_par(banco)
    responder(endereco, f"{par}/1", "passou", "falhou", "uma")
    segunda = f"/rotular/{par.rsplit('/', 1)[1]}/1"
    campos = abrir(endereco, segunda).campos | {"observacao": "outra"}
    assert pedir(endereco, segunda, campos).status == 303
    tela = abrir(endereco, f"{par}/1")
    assert tela.campos["observacao"] == "uma\noutra"
    # Reenviar sem mexer em nada não troca o que está gravado.
    assert pedir(endereco, f"{par}/1", tela.campos).status == 303
    assert [linha[3] for linha in gravados(banco)] == ["uma", "outra"]


def test_rodada_de_uma_pergunta_continua_como_era(endereco, banco):
    execucao, _ = montar(banco, 2)
    with Session(banco) as sessao, sessao.begin():
        rodada = criar_rodada(
            sessao, execucao, criterio="claro", pergunta="Foi claro?", anotador=QUEM
        )
    tela = abrir(endereco, f"/rotular/{rodada}/1")
    assert "Foi claro?" in tela.texto and len(tela.todos("fieldset")) == 1
    campos = tela.campos | {"resultado": "passou"}
    assert pedir(endereco, f"/rotular/{rodada}/1", campos).destino == f"/rotular/{rodada}"
    assert pedir(endereco, f"/rotular/{rodada}").destino == f"/rotular/{rodada}/2"
    assert gravados(banco) == [(1, "claro", "passou", None)]


# A lista de rodadas


def linhas_da_lista(endereco) -> list[tuple[str, str]]:
    """O texto do botão e o endereço dele, por linha."""
    html = pedir(endereco, "/rotular").html
    itens = re.findall(r"<li>\s*<div>.*?</li>", html, re.S)
    return [re.search(r'class="botao" href="([^"]+)".*?>([^<]+)</a>', i).group(2, 1) for i in itens]


def test_o_par_aparece_como_uma_linha_e_abre_as_duas_perguntas(endereco, banco):
    par = novo_par(banco)
    assert linhas_da_lista(endereco) == [("Começar", par)]
    lista = abrir(endereco, "/rotular")
    assert "respondeu-ao-pedido e foi-cordial" in lista.texto and "0 de 2" in lista.texto
    for criterio in CRITERIOS:
        assert criterio.pergunta in lista.texto
    assert f"{par}/sair" in [a.get("href") for a in lista.todos("a")]

    # Meia resposta, dada na tela de uma pergunta, não conta como conversa feita.
    segunda = par.rsplit("/", 1)[1]
    avulsa = {"visto": "sem-resposta", "resultado": "falhou", "observacao": ""}
    envio = pedir(endereco, f"/rotular/{segunda}/1", avulsa)
    assert "0 de 2" in abrir(endereco, "/rotular").texto
    # Qualquer uma das duas leva à tela das duas perguntas.
    primeira = par.split("/")[2]
    assert envio.destino == f"/rotular/{segunda}"
    for rodada in (primeira, segunda):
        assert pedir(endereco, f"/rotular/{rodada}").destino == par

    campos = abrir(endereco, f"{par}/1").campos | {"resposta1": "passou"}
    assert pedir(endereco, f"{par}/1", campos).status == 303
    assert linhas_da_lista(endereco) == [("Continuar", par)]
    assert "1 de 2" in abrir(endereco, "/rotular").texto
    responder(endereco, f"{par}/2")
    assert linhas_da_lista(endereco) == [("Rever", f"{par}/1")]
    assert len(abrir(endereco, f"{par}/1").todos("fieldset")) == 2


def test_rodada_repetida_que_e_de_um_par_continua_no_par(endereco, banco):
    par = novo_par(banco)
    with Session(banco) as sessao:
        execucao = sessao.scalar(select(RodadaRotulo.execucao_id).distinct())
    campos = {"criterio": "foi-cordial", "pergunta": "Foi?", "anotador": QUEM, "quantidade": "2"}
    recusa = pedir(endereco, "/rotular", campos | {"execucao": str(execucao)})
    assert recusa.status == 422 and "já existe" in recusa.html
    (botao,) = re.findall(r'href="([^"]+)">Continuar a rodada', recusa.html)
    assert pedir(endereco, botao).destino == par


def test_rodadas_avulsas_nunca_viram_par(endereco, banco):
    """Uma conversa só: as duas rodadas têm a mesma ordem, mas foram criadas uma de cada vez."""
    execucao, _ = montar(banco, 1)
    avulsas = []
    for criterio in ("claro", "gentil"):
        with Session(banco) as sessao, sessao.begin():
            avulsas.append(
                criar_rodada(sessao, execucao, criterio=criterio, pergunta="Foi?", anotador=QUEM)
            )
    par = novo_par(banco)
    assert linhas_da_lista(endereco) == [
        ("Começar", par),
        ("Começar", f"/rotular/{avulsas[1]}"),
        ("Começar", f"/rotular/{avulsas[0]}"),
    ]
    for rodada in avulsas:
        assert pedir(endereco, f"/rotular/{rodada}").destino == f"/rotular/{rodada}/1"


# Ritmo


def test_tempo_que_falta_so_aparece_depois_de_medido(endereco, banco):
    par = novo_par(banco, 40)
    for ordem in range(1, 6):
        responder(endereco, f"{par}/{ordem}")
    assert "ainda não foi medido" in abrir(endereco, f"{par}/pausa").texto
    assert "Tempo que falta" not in abrir(endereco, f"{par}/6").texto
    responder(endereco, f"{par}/6")
    # As respostas do teste saem em milissegundos: a hora de cada uma passa a ser de 45 em 45 s.
    with Session(banco) as sessao, sessao.begin():
        sessao.execute(
            update(RotuloHumano)
            .where(RotuloHumano.resultado.is_not(None))
            .values(rotulado_em=func.now() + RotuloHumano.ordem * text("interval '45 seconds'"))
        )
    pausa = abrir(endereco, f"{par}/pausa").texto
    # 34 conversas de 45 segundos: 25,5 minutos.
    assert "cerca de 26 minutos" in pausa and "Foi medido no seu ritmo: 45 segundos" in pausa
    assert "mediana de 5 intervalos" in pausa
    texto = abrir(endereco, f"{par}/7").texto
    assert "Tempo que falta: cerca de 26 minutos, medido no seu ritmo." in texto


@pytest.mark.parametrize(
    ("segundos", "esperado"),
    [
        (0.2, "menos de 1 minuto"),
        (60, "cerca de 1 minuto"),
        (3570, "cerca de 1 h"),
        (5700, "cerca de 1 h 35 min"),
    ],
)
def test_duracao_por_extenso(segundos, esperado):
    assert _duracao(segundos) == esperado


# Endereços e saídas


def test_o_topo_avisa_antes_de_abrir_as_execucoes(endereco, banco):
    def do_topo(caminho):
        return [d["href"] for d in abrir(endereco, caminho).todos("a")][1:3]

    par = novo_par(banco)
    for caminho in (f"{par}/1", f"{par}/pausa", f"{par}/sair"):
        assert do_topo(caminho) == [f"{par}/sair"] * 2
    aviso = abrir(endereco, f"{par}/sair")
    assert "A rodada ainda não terminou" in aviso.texto and "Faltam 2 conversas" in aviso.texto
    assert [d["href"] for d in aviso.todos("a")][-2:] == [par, "/"]
    for ordem in (1, 2):
        ultima = responder(endereco, f"{par}/{ordem}")
    assert ultima.destino == par
    assert do_topo(par) == ["/", "/"]
    fim = abrir(endereco, par)
    assert "Obrigado" in fim.texto and "nas 2 conversas" in fim.texto
    assert not re.search(r"acert|%|concord|falh|pass", fim.texto.lower())
    assert pedir(endereco, f"{par}/sair").destino == "/"
    assert pedir(endereco, f"{par}/pausa").destino == par


def test_o_que_nao_forma_par_nao_existe(endereco, banco):
    par = novo_par(banco)
    _, _, a, b = par.split("/")
    outro = novo_par(banco).split("/")
    campos = {"visto": "sem-resposta"} | marcar()
    for caminho in (
        f"/rotular-par/{b}/{a}",
        f"/rotular-par/{a}/{a}",
        f"/rotular-par/{a}/{outro[3]}",
        f"/rotular-par/{a}/{uuid.uuid4()}",
        "/rotular-par/x/y",
    ):
        for final in ("", "/pausa", "/sair", "/1"):
            assert pedir(endereco, caminho + final).status == 404
        assert pedir(endereco, f"{caminho}/1", campos).status == 404
    for ordem in ("0", "3", "-1", "201", "9" * 30, "x"):
        assert pedir(endereco, f"{par}/{ordem}").status == 404
        assert pedir(endereco, f"{par}/{ordem}", campos).status == 404
    assert gravados(banco) == []


def test_texto_hostil_aparece_como_texto(endereco, banco):
    par = novo_par(banco, falas=(("cliente", HOSTIL), ("agente", HOSTIL)), nome="<b>Marina</b>")
    responder(endereco, f"{par}/1", "passou", "passou", HOSTIL)
    velha = {"visto": "sem-resposta"} | marcar("falhou", "falhou", HOSTIL)
    telas = [pedir(endereco, f"{par}/1"), pedir(endereco, f"{par}/1", velha)]
    assert [t.status for t in telas] == [200, 409]
    for resposta in telas:
        tela = Tela(resposta.html)
        assert [s.get("src") for s in tela.todos("script")] == ["/estaticos/htmx.min.js"]
        assert not tela.todos("img") and not tela.todos("b") and "49" not in tela.texto
        assert tela.texto.count("<script>alert(1)</script>") >= 2
    assert "\u202e" not in telas[0].html
