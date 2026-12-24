"""O painel antes de qualquer tela: modelos, estilo, texto hostil e proteções, sem banco."""

import hashlib
import http.client
import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi import Depends
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy import create_engine
from starlette.requests import Request

import crivo.painel
from crivo.banco.conexao import criar_motor
from crivo.painel.app import NaoEncontrado, pagina
from crivo.painel.seguranca import CAMPOS_MAXIMOS, CORPO_MAXIMO, ler_formulario

PASTA = Path(crivo.painel.__file__).parent
MODELOS = sorted((PASTA / "modelos").rglob("*.html"))
ESTILOS = sorted((PASTA / "estaticos").rglob("*.css"))

PROIBIDO = {
    "escape desligado": r"\|\s*safe\b|Markup|autoescape",
    "estilo no HTML": r"\sstyle\s*=|<style\b",
    "evento no HTML": r"\son\w+\s*=|hx-on|javascript:",
    "script embutido": r"<script\b(?![^>]*\ssrc=)",
    "endereço externo": r"https?:|(?:src|href|action|hx-\w+)\s*=\s*[\"']?//",
}


def achados(texto):
    return [nome for nome, padrao in PROIBIDO.items() if re.search(padrao, texto, re.IGNORECASE)]


@pytest.mark.parametrize("modelo", MODELOS, ids=lambda m: m.name)
def test_modelo_nao_tem_script_estilo_nem_endereco_externo(modelo):
    assert achados(modelo.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "trecho",
    [
        "{{ fala | safe }}",
        "{% autoescape false %}",
        '<p style="color: red">',
        '<a onclick="x()">',
        "<script>x()</script>",
        '<script src="https://cdn.example/x.js"></script>',
        '<img src="//cdn.example/x.png">',
        '<a href="javascript:x()">',
    ],
)
def test_a_busca_por_trecho_proibido_acha_cada_um(trecho):
    assert achados(trecho)


def test_codigo_do_painel_nao_desliga_o_escape():
    for arquivo in PASTA.rglob("*.py"):
        texto = arquivo.read_text(encoding="utf-8")
        assert not re.search(r"Markup|autoescape=(?!True)", texto), arquivo.name


def test_estilo_nao_busca_nada_de_fora():
    for arquivo in ESTILOS:
        assert not re.search(r"url\(|@import", arquivo.read_text(encoding="utf-8")), arquivo.name


def test_htmx_e_o_arquivo_publicado():
    dados = (PASTA / "estaticos" / "htmx.min.js").read_bytes()
    esperado = "d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717"
    assert hashlib.sha256(dados).hexdigest() == esperado
    licenca = (PASTA / "estaticos" / "LICENCA-htmx.txt").read_text(encoding="utf-8")
    assert licenca.startswith("Zero-Clause BSD")


def _cores():
    """As cores de cada tema; o escuro só troca parte delas."""
    estilo = (PASTA / "estaticos" / "estilo.css").read_text(encoding="utf-8")
    claro, escuro = (
        dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6});", bloco))
        for bloco in re.findall(r":root \{(.*?)\}", estilo, re.DOTALL)
    )
    return {"claro": claro, "escuro": claro | escuro}


def _contraste(uma, outra):
    """Razão de contraste da WCAG 2."""

    def luminancia(cor):
        canais = (int(cor[i : i + 2], 16) / 255 for i in (1, 3, 5))
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in canais)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    menor, maior = sorted((luminancia(uma), luminancia(outra)))
    return (maior + 0.05) / (menor + 0.05)


@pytest.mark.parametrize("tema", ["claro", "escuro"])
def test_contraste_do_texto_nos_dois_temas(tema):
    cores = _cores()[tema]
    textos = ("texto", "apoio", "ligacao", "passou", "falhou", "nao-avaliavel")
    pares = [(texto, fundo) for texto in textos for fundo in ("fundo", "papel")]
    pares += [("aviso-texto", "aviso-fundo"), ("topo-texto", "topo-fundo")]
    pares += [("topo-marca", "topo-fundo")]
    fracos = {par: r for par in pares if (r := _contraste(*(cores[c] for c in par))) < 4.5}
    assert fracos == {}


def test_conta_do_contraste():
    assert _contraste("#000000", "#ffffff") == pytest.approx(21)
    assert _contraste("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)


HOSTIL = (
    "<script>fetch('/roubo')</script>\n"
    "<img src=x onerror=alert(1)> \"aspas\" 'simples' &amp; {{ 7*7 }} {% raw %}"
    "\x00\x1b[31m\u202eotxet\u2066 fim \ud800"
)
# Sem controle nem direção; o meio par substituto vira interrogação.
VISIVEL = (
    "<script>fetch('/roubo')</script>\n"
    "<img src=x onerror=alert(1)> \"aspas\" 'simples' &amp; {{ 7*7 }} {% raw %}"
    "[31motxet fim ?"
)
MODELOS_DE_TESTE = {
    "hostil.html": """{% extends "base.html" %}
{% block titulo %}{{ fala|texto }}{% endblock %}
{% block conteudo %}
<p id="fala" class="conversa" title="{{ fala|texto }}">{{ fala|texto }}</p>
{% endblock %}""",
    "falta.html": "{{ nao_existe }}",
    "partes_teste.html": """{% from "partes.html" import resultado, nao_lida %}
{% for valor in ("passou", "falhou", "nao_avaliavel") %}{{ resultado(valor) }}{% endfor %}
{{ nao_lida("/execucoes/1?a=\\"&revelar=1") }}""",
}
SEGREDO = "senha-ficticia-do-banco"


@pytest.fixture
def executados():
    """O que as rotas de teste chegaram a fazer."""
    return []


@pytest.fixture
def acrescentar(executados):
    def _acrescentar(app):
        modelos = app.state.modelos
        modelos.loader = ChoiceLoader([DictLoader(MODELOS_DE_TESTE), modelos.loader])

        @app.get("/teste/hostil")
        def hostil(request: Request):
            return pagina(request, "hostil.html", aviso=HOSTIL.replace("\n", " "), fala=HOSTIL)

        @app.get("/teste/modelo/{nome}")
        def modelo(request: Request, nome: str):
            return pagina(request, nome)

        @app.get("/teste/quebra")
        def quebra():
            raise RuntimeError(f"[SQL: SELECT texto] {SEGREDO}")

        @app.get("/teste/banco")
        def banco(request: Request):
            with request.app.state.motor.connect():
                pass

        @app.get("/teste/sumiu")
        def sumiu():
            raise NaoEncontrado

        @app.get("/teste/numero/{valor}")
        def numero(valor: int):
            return {"valor": valor}

        @app.post("/teste/gravar")
        def gravar(request: Request, campos: dict = Depends(ler_formulario)):  # noqa: B008
            executados.append(campos)
            return {"gravado": True}

        @app.post("/teste/sem-ler")
        def sem_ler():
            executados.append("sem ler")
            return {"gravado": True}

    return _acrescentar


@pytest.fixture
def endereco(painel, acrescentar):
    def nunca():
        raise AssertionError("o painel abriu o banco sem precisar")

    motor = create_engine("postgresql+psycopg://", creator=nunca)
    with painel(motor, acrescentar) as endereco:
        yield endereco


class Resposta:
    def __init__(self, resposta):
        self.status = resposta.status
        self.cabecalhos = {nome.lower(): valor for nome, valor in resposta.getheaders()}
        self.dados = resposta.read()

    @property
    def texto(self):
        return self.dados.decode("utf-8")


def pedir(endereco, caminho, metodo="GET", corpo=None, *, host=None, **cabecalhos):
    """`cabecalhos` com _ no lugar do hífen; host=False não envia Host."""
    destino = urlsplit(endereco)
    conexao = http.client.HTTPConnection(destino.hostname, destino.port, timeout=10)
    try:
        conexao.putrequest(metodo, caminho, skip_host=True, skip_accept_encoding=True)
        if host is not False:
            conexao.putheader("Host", host or destino.netloc)
        if isinstance(corpo, bytes) and "transfer_encoding" not in cabecalhos:
            conexao.putheader("Content-Length", str(len(corpo)))
        for nome, valor in cabecalhos.items():
            conexao.putheader(nome.replace("_", "-"), valor)
        conexao.endheaders(corpo)
        return Resposta(conexao.getresponse())
    finally:
        conexao.close()


def enviar(endereco, corpo=b"a=1", caminho="/teste/gravar", **cabecalhos):
    padrao = {"origin": endereco, "content_type": "application/x-www-form-urlencoded"}
    enviados = {nome: valor for nome, valor in (padrao | cabecalhos).items() if valor is not None}
    return pedir(endereco, caminho, "POST", corpo, **enviados)


class Leitor(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.etiquetas, self.fala, self.dentro = [], "", False
        self.feed(html)
        self.close()

    def handle_starttag(self, nome, atributos):
        self.etiquetas.append((nome, dict(atributos)))
        self.dentro = dict(atributos).get("id") == "fala"

    def handle_endtag(self, nome):
        self.dentro = False

    def handle_data(self, dados):
        if self.dentro:
            self.fala += dados


def test_texto_hostil_aparece_como_texto(endereco):
    resposta = pedir(endereco, "/teste/hostil")
    assert resposta.status == 200
    pagina_lida = Leitor(resposta.texto)
    assert pagina_lida.fala == VISIVEL
    (fala,) = [atributos for _, atributos in pagina_lida.etiquetas if atributos.get("id") == "fala"]
    assert fala == {"id": "fala", "class": "conversa", "title": VISIVEL}
    # Só o que a base tem: nada do texto virou etiqueta.
    assert [a for nome, a in pagina_lida.etiquetas if nome == "script"] == [
        {"src": "/estaticos/htmx.min.js", "defer": None}
    ]
    assert not [nome for nome, _ in pagina_lida.etiquetas if nome == "img"]
    assert "49" not in resposta.texto


def test_variavel_que_falta_e_erro(endereco, capfd):
    resposta = pedir(endereco, "/teste/modelo/falta.html")
    assert resposta.status == 500
    assert "nao_existe" not in resposta.texto
    assert "Erro no painel: UndefinedError em app.py, linha " in capfd.readouterr().err


def test_resultado_tem_palavra_e_simbolo(endereco):
    texto = pedir(endereco, "/teste/modelo/partes_teste.html").texto
    for simbolo, palavra in (("✓", "Passou"), ("✕", "Falhou"), ("–", "Não avaliável")):
        assert f'<span aria-hidden="true">{simbolo}</span> {palavra}</span>' in texto
    assert "Ninguém leu as conversas desta execução ainda." in texto
    assert 'href="/execucoes/1?a=&#34;&amp;revelar=1">Mostrar mesmo assim</a>' in texto


@pytest.mark.parametrize("caminho", ["/docs", "/redoc", "/openapi.json", "/nada", "/estaticos/x"])
def test_endereco_que_nao_existe(endereco, caminho):
    resposta = pedir(endereco, caminho)
    assert resposta.status == 404
    assert "<h1>Página não encontrada</h1>" in resposta.texto


@pytest.mark.parametrize("caminho", ["/teste/sumiu", "/teste/numero/%3Cb%3Eabc"])
def test_id_inexistente_ou_malformado_da_a_mesma_pagina(endereco, caminho):
    resposta = pedir(endereco, caminho)
    assert resposta.status == 404
    assert "<h1>Página não encontrada</h1>" in resposta.texto
    assert "abc" not in resposta.texto


def test_estatico_fica_dentro_da_pasta(endereco):
    for caminho in ("/estaticos/../app.py", "/estaticos/%2e%2e/app.py", "/estaticos/..%5capp.py"):
        assert pedir(endereco, caminho).status == 404


@pytest.mark.parametrize(
    ("arquivo", "tipo"),
    [("htmx.min.js", "text/javascript"), ("estilo.css", "text/css"), ("icone.svg", "image/svg")],
)
def test_tipo_do_estatico(endereco, arquivo, tipo):
    resposta = pedir(endereco, f"/estaticos/{arquivo}")
    assert resposta.status == 200
    # Com nosniff, o navegador recusa script e estilo com outro tipo.
    assert resposta.cabecalhos["content-type"].startswith(tipo)
    assert resposta.cabecalhos["cache-control"] == "no-cache"


CSP = {
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self'",
    "connect-src 'self'",
    "img-src 'self'",
    "form-action 'self'",
    "base-uri 'none'",
    "frame-ancestors 'none'",
}


@pytest.mark.parametrize(
    ("caminho", "opcoes", "status"),
    [
        ("/teste/hostil", {}, 200),
        ("/estaticos/estilo.css", {}, 200),
        ("/nada", {}, 404),
        ("/teste/hostil", {"metodo": "HEAD"}, 405),
        ("/teste/quebra", {}, 500),
        ("/teste/hostil", {"host": "site.example"}, 400),
        ("/teste/gravar", {"metodo": "POST", "corpo": b"a=1"}, 403),
    ],
)
def test_toda_resposta_tem_os_cabecalhos(endereco, caminho, opcoes, status):
    resposta = pedir(endereco, caminho, **opcoes)
    assert resposta.status == status
    assert set(resposta.cabecalhos["content-security-policy"].split("; ")) == CSP
    assert resposta.cabecalhos["x-content-type-options"] == "nosniff"
    assert resposta.cabecalhos["referrer-policy"] == "same-origin"
    assert resposta.cabecalhos["cross-origin-resource-policy"] == "same-origin"
    assert resposta.cabecalhos["cross-origin-opener-policy"] == "same-origin"
    if not caminho.startswith("/estaticos"):
        assert resposta.cabecalhos["cache-control"] == "no-store"
    assert "server" not in resposta.cabecalhos
    assert "access-control-allow-origin" not in resposta.cabecalhos


def test_host_da_propria_maquina(endereco):
    porta = urlsplit(endereco).port
    for host in (f"127.0.0.1:{porta}", f"localhost:{porta}", f"LOCALHOST:{porta}"):
        assert pedir(endereco, "/teste/hostil", host=host).status == 200


def test_host_de_fora_e_recusado(endereco):
    porta = urlsplit(endereco).port
    hosts = ("site.example", f"site.example:{porta}", "127.0.0.1", "127.0.0.1:1", f"[::1]:{porta}")
    for host in (*hosts, f"127.0.0.1:{porta}.site.example", f"site.example@127.0.0.1:{porta}"):
        resposta = pedir(endereco, "/teste/hostil", host=host)
        assert resposta.status == 400, host
        assert "roubo" not in resposta.texto
        assert "site.example" not in resposta.texto
        # Nem o estático, para o site não saber que o painel existe.
        assert pedir(endereco, "/estaticos/estilo.css", host=host).status == 400
    # Cabeçalho de proxy não troca o endereço.
    assert pedir(endereco, "/teste/hostil", host="x", x_forwarded_host=hosts[2]).status == 400
    assert pedir(endereco, "/teste/hostil", host=False).status == 400


def test_formulario_do_proprio_painel(endereco, executados):
    corpo = b"nome=Jos%C3%A9+da+Silva&vazio=&sinais=%26%3D%2B"
    assert enviar(endereco, corpo).status == 200
    assert executados == [{"nome": "José da Silva", "vazio": "", "sinais": "&=+"}]
    local = endereco.replace("127.0.0.1", "localhost")
    assert enviar(endereco, host=urlsplit(local).netloc, origin=local).status == 200


def test_pedido_de_outro_site_e_recusado(endereco, executados):
    porta = urlsplit(endereco).port
    for origem in (
        None,
        "null",
        "http://site.example",
        f"http://site.example:{porta}",
        f"https://127.0.0.1:{porta}",
        "http://127.0.0.1:1",
        f"http://localhost:{porta}",  # o painel foi aberto pelo outro nome
        f"{endereco}.site.example",
        f"{endereco}/",
    ):
        for caminho in ("/teste/gravar", "/teste/sem-ler"):
            assert enviar(endereco, caminho=caminho, origin=origem).status == 403, origem
        for metodo in ("PUT", "PATCH", "DELETE", "OPTIONS"):
            extras = {} if origem is None else {"origin": origem}
            assert pedir(endereco, "/teste/gravar", metodo, **extras).status == 403
        if origem is not None:
            assert pedir(endereco, "/teste/hostil", origin=origem).status == 403
    assert executados == []


def test_corpo_grande_e_recusado(endereco, executados):
    cabe = b"a=" + b"x" * (CORPO_MAXIMO - 2)
    assert enviar(endereco, cabe).status == 200
    executados.clear()
    for caminho in ("/teste/gravar", "/teste/sem-ler"):
        assert enviar(endereco, cabe + b"x", caminho).status == 413
        em_blocos = b"%x\r\n%s\r\n0\r\n\r\n" % (len(cabe) + 1, cabe + b"x")
        assert enviar(endereco, em_blocos, caminho, transfer_encoding="chunked").status == 413
    assert executados == []


def test_tamanho_declarado_e_recusado_sem_esperar_o_corpo(endereco, executados):
    declarado = str(CORPO_MAXIMO + 1)
    assert enviar(endereco, None, content_length=declarado).status == 413
    assert executados == []


def test_corpo_em_blocos_dentro_do_limite(endereco, executados):
    assert enviar(endereco, b"3\r\na=1\r\n0\r\n\r\n", transfer_encoding="chunked").status == 200
    assert executados == [{"a": "1"}]


def test_so_formulario_e_aceito(endereco, executados):
    for tipo in (None, "application/json", "text/plain", "multipart/form-data; boundary=x"):
        for caminho in ("/teste/gravar", "/teste/sem-ler"):
            assert enviar(endereco, caminho=caminho, content_type=tipo).status == 415, tipo
    assert executados == []
    aceito = "application/x-www-form-urlencoded; charset=UTF-8"
    assert enviar(endereco, content_type=aceito).status == 200


@pytest.mark.parametrize(
    "corpo",
    [b"a=1&a=2", b"a=%ff", b"a=\xff", b"&".join(b"c%d=" % n for n in range(CAMPOS_MAXIMOS + 1))],
    ids=["repetido", "utf-8", "ascii", "campos demais"],
)
def test_formulario_invalido(endereco, executados, corpo):
    resposta = enviar(endereco, corpo)
    assert resposta.status == 400
    assert "<h1>Formulário inválido</h1>" in resposta.texto
    assert executados == []


def test_erro_inesperado_nao_mostra_detalhe(endereco, capfd):
    resposta = pedir(endereco, "/teste/quebra")
    assert resposta.status == 500
    assert "<h1>Algo deu errado no painel</h1>" in resposta.texto
    saida = "".join(capfd.readouterr())
    assert re.search(r"Erro no painel: RuntimeError em test_painel\.py, linha \d+\.", saida)
    for proibido in (SEGREDO, "SELECT", "Traceback"):
        assert proibido not in resposta.texto + saida
    # Continua atendendo.
    assert pedir(endereco, "/teste/hostil").status == 200


def test_banco_fora_do_ar(painel, acrescentar, capfd):
    motor = criar_motor(f"postgresql+psycopg://usuario:{SEGREDO}@127.0.0.1:1/banco_ficticio")
    with painel(motor, acrescentar) as endereco:
        resposta = pedir(endereco, "/teste/banco")
        assert resposta.status == 503
        assert "<h1>O banco não respondeu</h1>" in resposta.texto
        for proibido in (SEGREDO, "usuario", "banco_ficticio", "psycopg", "Traceback"):
            assert proibido not in resposta.texto + "".join(capfd.readouterr())


def test_aviso_e_parte_atual_na_base(endereco):
    assert '<aside class="aviso"' in pedir(endereco, "/teste/hostil").texto
    nada = pedir(endereco, "/rotular/nada").texto
    assert '<aside class="aviso"' not in nada
    assert re.findall(r'aria-current="true">(\w+)', nada) == ["Rotular"]
    assert re.findall(r'aria-current="true">(\w+)', pedir(endereco, "/execucoes/x").texto) == [
        "Execuções"
    ]


def test_painel_nao_carrega_agente_nem_a_linha_de_comando():
    codigo = """
import sys
from sqlalchemy import create_engine
from crivo.painel.app import criar_app
criar_app(create_engine("postgresql+psycopg://"), 1)
import crivo.banco.julgamento, crivo.calibracao, crivo.juiz  # o que o painel lê do juiz
proibidos = "cli adaptadores agentes_remotos execucao isolamento participantes processo_agente demo"
print([m for m in proibidos.split() if f"crivo.{m}" in sys.modules])
"""
    saida = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True)  # noqa: S603
    assert saida.stdout.strip() == "[]", saida.stderr


def test_linha_de_comando_nao_carrega_o_servidor_web():
    codigo = "import sys, crivo.cli; print({'fastapi', 'starlette', 'uvicorn'} & set(sys.modules))"
    saida = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True)  # noqa: S603
    assert saida.stdout.strip() == "set()", saida.stderr
