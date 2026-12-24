"""Rotular às cegas pelo painel de verdade, por HTTP. Conversas, nomes e respostas são fictícios."""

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
from sqlalchemy import Engine, event, make_url, select, text
from sqlalchemy.orm import Session

from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import (
    Conversa,
    Execucao,
    LeituraSimulador,
    RodadaRotulo,
    RotuloHumano,
    Tarefa,
    Turno,
    Veredito,
)
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import Cenario

HOSTIL = (
    "<script>alert(1)</script><img src=x onerror=alert(2)> </textarea>\"a\" 'b' {{ 7*7 }}"
    "\x1b[31m\u202efim"
)
PERGUNTA = "O atendente respondeu ao que o cliente pediu?"
FALAS = (("cliente", "Quero dois x-salada."), ("agente", "Qual é o endereço?"))


@pytest.fixture
def banco(banco_proprio: str) -> Iterator[Engine]:
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


@pytest.fixture
def endereco(painel, banco) -> Iterator[str]:
    with painel(banco) as aberto:
        yield aberto


def montar(motor, *, pares=2, estado="concluida", falas=FALAS, persona=None, objetivo=None):
    """A x B. Tudo o que a tela não pode mostrar traz "secreto" ou um nome fácil de achar."""
    cenario = Cenario.model_validate(
        {
            "id": f"cenario-secreto-{uuid.uuid4().hex[:8]}",
            "persona": persona or {"nome": "Marina Exemplo", "descricao": "Direta."},
            "objetivo": objetivo or "Pedir dois x-salada.",
            "limite_turnos": 10,
            "criterios": [{"id": "criterio-secreto", "tipo": "texto", "nao_contem": "grátis"}],
        }
    )
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, cenario).id
        execucao = criar_execucao(
            sessao,
            lados={
                lado: DadosLado(f"agente_secreto:{lado}", modelo=f"modelo-secreto-{lado}")
                for lado in "AB"
            },
            rotulo="rotulo-secreto",
            semente=1,
            repeticoes=pares,
            modo="llm",
            simulador={"modelo": "simulador-secreto"},
        )
        execucao.estado = estado
        for ordem in range(pares * 2):
            comum = {
                "execucao_id": execucao.id,
                "cenario_versao_id": versao,
                "ordem": ordem,
                "semente": 7,
                "tentativa": 1,
            }
            lado = "AB"[ordem % 2]
            tarefa = Tarefa(lado=lado, repeticao=ordem // 2 + 1, estado="concluida", **comum)
            sessao.add(tarefa)
            sessao.flush()
            conversa = Conversa(
                tarefa_id=tarefa.id,
                encerramento="satisfeito",
                estado_final={"estado-secreto": 1},
                simulador_invalido=[
                    {"motivo": "inventou_fato", "turno": 1, "trecho": "trecho-secreto"}
                ],
                turnos=[
                    Turno(
                        ordem=i,
                        papel=papel,
                        texto=fala,
                        chamadas=[{"nome": "ferramenta_secreta", "argumentos": {}}],
                    )
                    for i, (papel, fala) in enumerate(falas)
                ],
                vereditos=[
                    Veredito(
                        criterio_id="criterio-secreto",
                        tipo="texto",
                        avaliador_versao="texto@secreto",
                        resultado="passou" if lado == "A" else "falhou",
                        evidencia=f"evidencia-secreta-{lado}",
                    )
                ],
                **comum,
            )
            sessao.add(conversa)
            sessao.flush()
            sessao.add(LeituraSimulador(conversa_id=conversa.id, invalido=False))
        return execucao.id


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
        cabecalhos = "\n".join(f"{nome}: {valor}" for nome, valor in self.cabecalhos.items())
        return f"{cabecalhos}\n{self.html}"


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
        self._textarea = self._select = None
        self.feed(self.html)

    def handle_starttag(self, nome, atributos):
        dados = dict(atributos)
        self.elementos.append((nome, dados))
        if nome == "input" and (dados.get("type") != "radio" or "checked" in dados):
            self.campos[dados["name"]] = dados.get("value", "")
        elif nome == "textarea":
            self._textarea = dados["name"]
            self.campos[self._textarea] = ""
        elif nome == "select":
            self._select = dados["name"]
            self.campos.setdefault(self._select, "")
        elif nome == "option" and "selected" in dados:
            self.campos[self._select] = dados["value"]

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


def nova(execucao, **campos) -> dict[str, str]:
    padrao = {"criterio": "claro", "pergunta": PERGUNTA, "anotador": "autor", "quantidade": "20"}
    return {"execucao": str(execucao)} | padrao | campos


def criar(endereco, execucao, **campos) -> str:
    """Cria pelo formulário e devolve o endereço da rodada."""
    resposta = pedir(endereco, "/rotular", nova(execucao, **campos))
    assert resposta.status == 303, Tela(resposta.html).texto
    assert resposta.destino.endswith("/1")
    return resposta.destino.removesuffix("/1")


def responder(endereco, caminho, resultado="passou", observacao="", **mais) -> Resposta:
    """Abre a conversa e envia o formulário dela, como o navegador faria."""
    campos = Tela(pedir(endereco, caminho).html).campos
    return pedir(
        endereco, caminho, campos | {"resultado": resultado, "observacao": observacao} | mais
    )


def gravados(motor) -> list[tuple]:
    with Session(motor) as sessao:
        return [
            tuple(linha)
            for linha in sessao.execute(
                select(RotuloHumano.ordem, RotuloHumano.resultado, RotuloHumano.observacao)
                .where(RotuloHumano.resultado.is_not(None))
                .order_by(RotuloHumano.ordem)
            )
        ]


def rodadas(motor) -> int:
    with Session(motor) as sessao:
        return len(sessao.scalars(select(RodadaRotulo.id)).all())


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


# Criar e continuar


def test_formulario_de_rodada_nova(endereco, banco):
    completa = montar(banco)
    incompleta = montar(banco, estado="interrompida")
    html = pedir(endereco, "/rotular").html
    tela = Tela(html)
    assert tela.campos == {
        "execucao": "",
        "criterio": "respondeu-ao-pedido",
        "pergunta": "Em cada fala, o atendente respondeu ao que o cliente perguntou ou pediu?",
        "anotador": "autor",
        "quantidade": "20",
    }
    assert [opcao["value"] for opcao in tela.todos("option")] == ["", str(completa)]
    assert str(completa)[:8] in tela.texto and str(incompleta)[:8] not in html
    assert "secret" not in html and "/comparar" not in html
    assert "Não abra a comparação desta execução antes de terminar." in tela.texto
    assert "Se ele disser qual versão é" in tela.texto
    assert "Não use seu nome, completo ou não, nem e-mail" in tela.texto


def test_seletor_tem_ate_50_execucoes(endereco, banco):
    with Session(banco) as sessao, sessao.begin():
        for _ in range(51):
            execucao = criar_execucao(sessao, lados={"A": DadosLado("m:a")}, rotulo=None, semente=1)
            execucao.estado = "concluida"
    assert len(Tela(pedir(endereco, "/rotular").html).todos("option")) == 1 + 50


def test_sem_execucao_completa_nao_ha_formulario(endereco):
    tela = Tela(pedir(endereco, "/rotular").html)
    assert not tela.todos("form")
    assert "Ainda não há execução completa" in tela.texto


def test_criar_leva_a_primeira_conversa_e_a_lista_mostra_o_andamento(endereco, banco):
    rodada = criar(endereco, montar(banco))
    assert "Conversa 1 de 4" in Tela(pedir(endereco, f"{rodada}/1").html).texto
    assert "0 de 4" in Tela(pedir(endereco, "/rotular").html).texto
    responder(endereco, f"{rodada}/1")
    lista = Tela(pedir(endereco, "/rotular").html)
    assert "1 de 4" in lista.texto and "Continuar" in lista.texto
    assert rodada in [a.get("href") for a in lista.todos("a")]
    assert rodadas(banco) == 1


@pytest.mark.parametrize(
    ("campo", "valor", "mensagem"),
    [
        ("execucao", "", "Escolha uma execução da lista."),
        ("execucao", "x' OR 1=1", "Escolha uma execução da lista."),
        ("criterio", "Foi Claro?", "O critério deve ter só letras minúsculas"),
        ("anotador", "Fulana de Tal", "O apelido deve ter só letras minúsculas"),
        ("anotador", "fulana@exemplo.com", "O apelido deve ter só letras minúsculas"),
        ("pergunta", " \n ", "Escreva a pergunta."),
        ("pergunta", "x" * 501, "A pergunta deve ter até 500 caracteres."),
        ("quantidade", "0", "Escreva um número de 1 a 200."),
        ("quantidade", "201", "Escreva um número de 1 a 200."),
        ("quantidade", "²", "Escreva um número de 1 a 200."),
        ("quantidade", "9" * 5000, "Escreva um número de 1 a 200."),
    ],
)
def test_erro_volta_ao_formulario_com_o_que_foi_digitado(endereco, banco, campo, valor, mensagem):
    enviado = nova(montar(banco), pergunta="Pergunta que não pode sumir?") | {campo: valor}
    resposta = pedir(endereco, "/rotular", enviado)
    tela = Tela(resposta.html)
    assert resposta.status == 422
    assert mensagem in tela.texto
    assert tela.campos == enviado | ({"execucao": ""} if campo == "execucao" else {})
    (errado,) = [d for n, d in tela.elementos if d.get("aria-invalid")]
    assert errado["name"] == campo and "autofocus" in errado
    assert f"erro-{campo}" in errado["aria-describedby"].split()
    assert rodadas(banco) == 0


def test_todos_os_erros_aparecem_de_uma_vez(endereco, banco):
    resposta = pedir(endereco, "/rotular", {})
    tela = Tela(pedir(endereco, "/rotular", {"execucao": str(montar(banco))}).html)
    assert resposta.status == 422
    assert len([d for _, d in tela.elementos if d.get("aria-invalid")]) == 4


def test_execucao_que_nao_existe_ou_nao_terminou(endereco, banco):
    montar(banco)
    for execucao in (uuid.uuid4(), montar(banco, estado="interrompida")):
        resposta = pedir(endereco, "/rotular", nova(execucao))
        assert resposta.status == 422 and "erro-execucao" in resposta.html
    assert rodadas(banco) == 0


def test_rodada_repetida_leva_a_continuacao(endereco, banco):
    execucao = montar(banco)
    rodada = criar(endereco, execucao)
    responder(endereco, f"{rodada}/1", "falhou")
    resposta = pedir(endereco, "/rotular", nova(execucao, pergunta="Outra pergunta?"))
    tela = Tela(resposta.html)
    assert resposta.status == 422
    assert "Esta rodada já existe." in tela.texto
    assert tela.campos["pergunta"] == "Outra pergunta?"
    assert rodada in [a.get("href") for a in tela.todos("a")]
    assert pedir(endereco, rodada).destino == f"{rodada}/2"
    assert rodadas(banco) == 1 and gravados(banco) == [(1, "falhou", None)]


def test_clique_duplo_em_criar_da_uma_rodada_so(endereco, banco):
    campos = nova(montar(banco))
    juntos = threading.Barrier(4)

    def enviar(_):
        juntos.wait(10)
        return pedir(endereco, "/rotular", campos).status

    with ThreadPoolExecutor(4) as grupo:
        assert sorted(grupo.map(enviar, range(4))) == [303, 422, 422, 422]
    assert rodadas(banco) == 1


@pytest.mark.parametrize("origem", ["", "null", "http://site.exemplo", "http://127.0.0.1:1"])
def test_outro_site_nao_cria_rodada_nem_grava_resposta(endereco, banco, origem):
    execucao = montar(banco)
    assert pedir(endereco, "/rotular", nova(execucao), origem=origem).status == 403
    assert rodadas(banco) == 0
    rodada = criar(endereco, execucao)
    campos = {"resultado": "passou", "observacao": "", "visto": "sem-resposta"}
    assert pedir(endereco, f"{rodada}/1", campos, origem=origem).status == 403
    assert gravados(banco) == []


def test_nenhum_get_grava(endereco, banco):
    execucao = montar(banco)
    pedir(endereco, "/rotular?" + urlencode(nova(execucao)))
    assert rodadas(banco) == 0
    rodada = criar(endereco, execucao)
    pedir(endereco, f"{rodada}/1?resultado=passou&observacao=x")
    assert gravados(banco) == []


# Responder


def test_rodada_de_20_do_comeco_ao_fim_sem_nenhuma_pista(endereco, banco):
    """O critério 4 da fase: tudo o que o navegador recebe é vasculhado."""
    execucao = montar(banco, pares=15)
    with Session(banco) as sessao:
        internos = [str(id_) for id_ in sessao.scalars(select(Conversa.id))]
    consultas: list[str] = []

    @event.listens_for(banco, "before_cursor_execute")
    def _anotar(_conexao, _cursor, comando, *_):
        consultas.append(comando)

    def consultadas() -> list[str]:
        feitas = consultas.copy()
        consultas.clear()
        return feitas

    primeira = pedir(endereco, "/rotular", nova(execucao))
    rodada = primeira.destino.removesuffix("/1")
    # A pessoa responde "falhou" só na nona; antes dela, a palavra seria pista.
    recebidas, telas, leituras, gravacoes = [primeira], [], [], []
    caminho = primeira.destino
    for ordem in range(1, 21):
        assert caminho == f"{rodada}/{ordem}"
        consultadas()
        tela = pedir(endereco, caminho)
        leituras.append(consultadas())
        # Sem resposta marcada, o erro também não dá pista.
        erro = pedir(endereco, caminho, {"visto": "sem-resposta", "observacao": ""})
        assert (tela.status, erro.status) == (200, 422)
        consultadas()
        envio = responder(endereco, caminho, "falhou" if ordem == 9 else "passou")
        gravacoes.append(consultadas())
        seguinte = pedir(endereco, envio.destino)
        recebidas += [tela, erro, envio, seguinte]
        telas.append(tela.html.replace(f"{rodada}/{ordem}", "ROTA").replace(rodada, "RODADA"))
        caminho = seguinte.cabecalhos.get("location")
    fim = recebidas[-1]
    assert caminho is None and fim.status == 200 and "Obrigado" in fim.html
    recebidas += [pedir(endereco, f"{rodada}/{n}") for n in (0, 21, 9)]
    recebidas.append(pedir(endereco, "/rotular/" + str(uuid.uuid4())))
    assert len(gravados(banco)) == 20

    proibidos = {
        "secret", "satisfeito", "inventou", "evidencia", "evidência", "/comparar", "server-timing",
        "etag", str(execucao), str(execucao)[:8], *internos,
    }  # fmt: skip
    for resposta in recebidas:
        visivel = resposta.tudo.lower()
        assert not [valor for valor in proibidos if valor in visivel]
        # As letras soltas dos lados, em texto, atributo ou endereço.
        assert not re.search(r"\b(vers[aã]o|lado|agente)\W{1,3}[ab]\b", visivel)
        assert not re.search(r"""["'>/=?&]\s*[AB]\s*["'<&]""", resposta.tudo)
        assert "par " not in Tela(resposta.html).texto.lower()
    # As conversas são iguais: se algo além do número mudasse, seria pista do lado.
    limpas = {re.sub(r"onversa \d+ de|onversa anterior|RODADA/\d+", "", t) for t in telas[1:]}
    assert len({re.sub(r"\s+", " ", t) for t in limpas}) == 1
    # Mesmo trabalho para qualquer conversa: o tempo de resposta não depende da versão.
    assert all(feitas == leituras[0] for feitas in leituras)
    assert all(feitas == gravacoes[0] for feitas in gravacoes)
    lidas = " ".join(leituras[0] + gravacoes[0])
    assert not re.search(r"veredito|tarefa|execucao_lado|leitura_simulador|chamada", lidas)


def test_a_busca_por_pista_acha_o_que_procura(endereco, banco):
    """Se a conversa da página da execução passasse pela mesma busca, seria pega."""
    html = pedir(endereco, f"/execucoes/{montar(banco)}?revelar=1").html
    assert "secret" in html and re.search(r"\b(vers[aã]o|lado|agente)\W{1,3}[ab]\b", html.lower())


def test_a_tela_recebe_so_item_cego(endereco, banco, monkeypatch):
    recebido = {}

    def espiar(request, modelo, **dados):
        recebido.update(dados)
        return original(request, modelo, **dados)

    from crivo.painel import rotulagem

    original = rotulagem.pagina
    monkeypatch.setattr(rotulagem, "pagina", espiar)
    rodada = criar(endereco, montar(banco))
    assert pedir(endereco, f"{rodada}/1").status == 200
    assert type(recebido.pop("item")).__name__ == "ItemCego"
    assert set(recebido) == {
        "status", "respostas", "limites", "resultado", "observacao", "visto", "erros", "conflito",
    }  # fmt: skip
    assert (recebido["resultado"], recebido["visto"]) == (None, "sem-resposta")


def test_mostra_pergunta_cliente_objetivo_e_falas(endereco, banco):
    rodada = criar(endereco, montar(banco))
    tela = Tela(pedir(endereco, f"{rodada}/1").html)
    for esperado in (
        PERGUNTA, "Marina Exemplo", "Direta.", "Pedir dois x-salada.", *(f for _, f in FALAS),
        "Sim, passou", "Não, falhou", "Não dá para avaliar",
        "As conversas foram geradas para teste. Nenhum cliente é real.",
    ):  # fmt: skip
        assert esperado in tela.texto
    # Nenhuma resposta vem marcada: seria sugestão.
    assert "resultado" not in tela.campos


def test_funciona_so_com_o_teclado_e_sem_javascript(endereco, banco):
    """Só controles nativos, na ordem da página; o percurso no navegador foi feito à mão."""
    rodada = criar(endereco, montar(banco))
    responder(endereco, f"{rodada}/1")
    for caminho in ("/rotular", f"{rodada}/1", f"{rodada}/2"):
        tela = Tela(pedir(endereco, caminho).html)
        for nome, dados in tela.elementos:
            if nome != "main":
                assert "tabindex" not in dados
            assert not [a for a in dados if a.startswith("hx-")]
        rotulos = {rotulo.get("for") for rotulo in tela.todos("label")}
        for nome, dados in tela.elementos:
            if nome in ("select", "textarea") or (
                nome == "input" and dados.get("type") not in ("radio", "hidden")
            ):
                assert dados["id"] in rotulos
    radios = [d for d in tela.todos("input") if d.get("type") == "radio"]
    assert [d["value"] for d in radios] == ["passou", "falhou", "nao_avaliavel"]
    assert len(tela.todos("fieldset")) == len(tela.todos("legend")) == 1
    assert [d.get("type") for d in tela.todos("button")] == ["submit"]


def test_parar_na_setima_e_voltar_abre_a_oitava(endereco, banco):
    rodada = criar(endereco, montar(banco, pares=5))
    for ordem in range(1, 8):
        responder(endereco, f"{rodada}/{ordem}")
    assert "7 de 10" in Tela(pedir(endereco, "/rotular").html).texto
    assert pedir(endereco, rodada).destino == f"{rodada}/8"


def test_no_meio_da_rodada_o_topo_avisa_antes_de_abrir_as_execucoes(endereco, banco):
    """As execuções mostram resultados. O aviso não impede, e some quando a rodada termina."""

    def do_topo(caminho):
        links = Tela(pedir(endereco, caminho).html).todos("a")
        return [link["href"] for link in links if link["href"] != "#conteudo"][:2]

    execucao = montar(banco, pares=1)
    assert do_topo("/rotular") == ["/", "/"]
    rodada = criar(endereco, execucao)
    for caminho in (f"{rodada}/1", "/rotular"):
        assert do_topo(caminho) == [f"{rodada}/sair"] * 2
    responder(endereco, f"{rodada}/1")
    aviso = pedir(endereco, f"{rodada}/sair")
    assert aviso.status == 200
    tela = Tela(aviso.html)
    assert "A rodada ainda não terminou" in tela.texto and "Falta 1 resposta de" in tela.texto
    destinos = [link["href"] for link in tela.todos("a")]
    assert destinos[-2:] == [rodada, "/"]
    assert "secret" not in aviso.tudo and str(execucao)[:8] not in aviso.tudo

    responder(endereco, f"{rodada}/2")
    for caminho in (rodada, "/rotular", f"{rodada}/1"):
        assert pedir(endereco, caminho).status == 200
    fim = pedir(endereco, f"{rodada}/sair")
    assert (fim.status, fim.destino) == (303, "/")
    assert do_topo("/rotular") == do_topo(rodada) == ["/", "/"]


def test_voltar_e_trocar_a_resposta(endereco, banco):
    rodada = criar(endereco, montar(banco))
    responder(endereco, f"{rodada}/1", "passou", "primeira\nimpressão")
    responder(endereco, f"{rodada}/2", "falhou")
    tela = Tela(pedir(endereco, f"{rodada}/1").html)
    assert tela.campos["resultado"] == "passou"
    assert tela.campos["observacao"] == "primeira\nimpressão"
    troca = responder(endereco, f"{rodada}/1", "nao_avaliavel", "mudei de ideia")
    assert troca.status == 303 and pedir(endereco, troca.destino).destino == f"{rodada}/3"
    assert gravados(banco) == [(1, "nao_avaliavel", "mudei de ideia"), (2, "falhou", None)]


@pytest.mark.parametrize("resultado", [None, "", "talvez"])
def test_sem_resposta_a_observacao_continua(endereco, banco, resultado):
    rodada = criar(endereco, montar(banco))
    campos = {"visto": "sem-resposta", "observacao": "\n  Não quero perder isto.\nNem isto."}
    if resultado is not None:
        campos["resultado"] = resultado
    resposta = pedir(endereco, f"{rodada}/1", campos)
    tela = Tela(resposta.html)
    assert resposta.status == 422
    assert "Escolha uma das três respostas." in tela.texto
    assert tela.campos["observacao"] == campos["observacao"]
    assert gravados(banco) == []


def test_observacao_grande_demais_continua_na_tela(endereco, banco):
    rodada = criar(endereco, montar(banco))
    resposta = responder(endereco, f"{rodada}/1", "falhou", "é" * 1001)
    tela = Tela(resposta.html)
    assert resposta.status == 422 and "até 1000 caracteres" in tela.texto
    assert (tela.campos["resultado"], tela.campos["observacao"]) == ("falhou", "é" * 1001)
    assert gravados(banco) == []


def test_clique_duplo_na_resposta(endereco, banco):
    rodada = criar(endereco, montar(banco))
    campos = Tela(pedir(endereco, f"{rodada}/1").html).campos
    # Com dado pessoal: o que fica gravado é diferente do enviado, e ainda é o mesmo envio.
    campos |= {"resultado": "falhou", "observacao": "Ligar para (11) 91234-5678\r\namanhã"}
    juntos = threading.Barrier(4)

    def enviar(_):
        juntos.wait(10)
        return pedir(endereco, f"{rodada}/1", campos).status

    with ThreadPoolExecutor(4) as grupo:
        assert list(grupo.map(enviar, range(4))) == [303] * 4
    ((ordem, resultado, observacao),) = gravados(banco)
    assert (ordem, resultado) == (1, "falhou")
    assert "91234" not in observacao and observacao.endswith("\namanhã")


def test_duas_abas_nao_trocam_a_resposta_sem_avisar(endereco, banco):
    """Vale também para a volta do navegador a uma tela guardada de antes da resposta."""
    rodada = criar(endereco, montar(banco))
    velha = Tela(pedir(endereco, f"{rodada}/1").html).campos
    responder(endereco, f"{rodada}/1", "passou", "da primeira aba")
    resposta = pedir(
        endereco, f"{rodada}/1", velha | {"resultado": "falhou", "observacao": "da segunda aba"}
    )
    tela = Tela(resposta.html)
    assert resposta.status == 409 and gravados(banco) == [(1, "passou", "da primeira aba")]
    assert "Nada foi trocado." in tela.texto and "da primeira aba" in tela.texto
    assert (tela.campos["resultado"], tela.campos["observacao"]) == ("falhou", "da segunda aba")
    # O foco leva até o aviso, que em tela estreita fica depois da conversa.
    assert [d["href"] for d in tela.todos("a") if "autofocus" in d] == [rodada]
    # Gravar de novo, já avisada, é a decisão da pessoa.
    assert pedir(endereco, f"{rodada}/1", tela.campos).status == 303
    assert gravados(banco) == [(1, "falhou", "da segunda aba")]


def test_duas_abas_ao_mesmo_tempo_uma_grava_e_a_outra_e_avisada(endereco, banco):
    rodada = criar(endereco, montar(banco))
    velha = Tela(pedir(endereco, f"{rodada}/1").html).campos
    juntos = threading.Barrier(3)

    def enviar(resultado):
        juntos.wait(10)
        return resultado, pedir(endereco, f"{rodada}/1", velha | {"resultado": resultado}).status

    with ThreadPoolExecutor(3) as grupo:
        saidas = dict(grupo.map(enviar, ("passou", "falhou", "nao_avaliavel")))
    assert sorted(saidas.values()) == [303, 409, 409]
    (vencedor,) = [resultado for resultado, status in saidas.items() if status == 303]
    assert gravados(banco) == [(1, vencedor, None)]


def test_banco_cai_ao_responder_e_nada_some_da_tela(endereco, banco, servidor):
    rodada = criar(endereco, montar(banco))
    campos = Tela(pedir(endereco, f"{rodada}/1").html).campos
    campos |= {"resultado": "falhou", "observacao": f"Escrevi bastante.\n{HOSTIL}"}
    with fora_do_ar(servidor, banco):
        resposta = pedir(endereco, f"{rodada}/1", campos)
        assert pedir(endereco, f"{rodada}/1").status == 503
    tela = Tela(resposta.html)
    assert resposta.status == 503 and "O banco não respondeu" in tela.texto
    assert tela.campos == campos
    assert len(tela.todos("script")) == 1 and not tela.todos("img")
    assert [f["action"] for f in tela.todos("form")] == [f"{rodada}/1"]
    assert gravados(banco) == []
    assert pedir(endereco, f"{rodada}/1", tela.campos).status == 303
    ((_, resultado, observacao),) = gravados(banco)
    assert resultado == "falhou" and observacao.startswith("Escrevi bastante.\n<script>")


def test_banco_cai_ao_criar_e_nada_some_da_tela(endereco, banco, servidor):
    execucao = montar(banco)
    campos = nova(execucao, pergunta="Pergunta longa que deu trabalho?")
    with fora_do_ar(servidor, banco):
        boa = pedir(endereco, "/rotular", campos)
        com_erro = pedir(endereco, "/rotular", campos | {"criterio": "Com Espaço"})
        assert pedir(endereco, "/rotular").status == 503
    assert (boa.status, com_erro.status) == (503, 503)
    assert Tela(boa.html).campos == campos
    assert Tela(com_erro.html).campos == campos | {"criterio": "Com Espaço"}
    assert rodadas(banco) == 0
    assert pedir(endereco, "/rotular", Tela(boa.html).campos).status == 303


def test_texto_hostil_aparece_como_texto(endereco, banco):
    execucao = montar(
        banco,
        falas=(("cliente", HOSTIL), ("agente", HOSTIL)),
        persona={"nome": "<b>Marina</b>", "descricao": "<img src=x onerror=alert(3)>"},
        objetivo="<script>alert(4)</script>",
    )
    rodada = criar(endereco, execucao, pergunta=f"Pergunta {HOSTIL}?")
    responder(endereco, f"{rodada}/1", "passou", HOSTIL)
    velha = {"visto": "sem-resposta", "resultado": "falhou", "observacao": HOSTIL}
    telas = [
        pedir(endereco, f"{rodada}/1"),
        pedir(endereco, "/rotular"),
        pedir(endereco, f"{rodada}/1", velha),
        pedir(endereco, "/rotular", dict.fromkeys(nova(execucao), HOSTIL)),
    ]
    assert [t.status for t in telas] == [200, 200, 409, 422]
    for resposta in telas:
        tela = Tela(resposta.html)
        assert [s.get("src") for s in tela.todos("script")] == ["/estaticos/htmx.min.js"]
        assert not tela.todos("img") and not tela.todos("b")
        assert "49" not in tela.texto
        assert not [a for _, d in tela.elementos for a in d if a.startswith("on")]
    conversa = Tela(telas[0].html)
    assert conversa.texto.count("<script>alert(1)</script>") >= 4  # duas falas e a pergunta
    assert "\x1b" not in telas[0].html and "\u202e" not in telas[0].html


@pytest.mark.parametrize("ordem", ["0", "5", "-1", "201", "9" * 30, "x", "1.5"])
def test_conversa_que_nao_existe(endereco, banco, ordem):
    rodada = criar(endereco, montar(banco))
    campos = {"visto": "sem-resposta", "resultado": "passou", "observacao": ""}
    for caminho in (f"{rodada}/{ordem}", f"/rotular/{uuid.uuid4()}/1", "/rotular/x/1"):
        assert pedir(endereco, caminho).status == 404
        assert pedir(endereco, caminho, campos).status == 404
    assert gravados(banco) == []


def test_depois_da_ultima_agradece_sem_mostrar_acerto(endereco, banco):
    execucao = montar(banco, pares=1)
    rodada = criar(endereco, execucao)
    for ordem in (1, 2):
        ultima = responder(endereco, f"{rodada}/{ordem}", "falhou")
    fim = Tela(pedir(endereco, ultima.destino).html)
    assert "Obrigado" in fim.texto and "2 respostas" in fim.texto
    assert not re.search(r"acert|%|concord|falh|pass", fim.texto.lower())
    assert "Rever" in Tela(pedir(endereco, "/rotular").html).texto
    with Session(banco) as sessao:
        assert sessao.get(Execucao, execucao).estado == "concluida"
