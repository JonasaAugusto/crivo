"""O painel em um navegador de verdade: o htmx roda, a conversa não, e nada sai desta máquina.

Usa o Microsoft Edge, que já vem no Windows, invisível e com perfil próprio. A prova são os
pedidos que chegam aos servidores do teste, e não o que o navegador desenha.
"""

import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.responses import HTMLResponse

from crivo.arvore_processos import ArvoreProcessos
from crivo.banco.conexao import criar_motor

LANCHONETE = Path(__file__).parents[2] / "cenarios" / "lanchonete"
BOA = "crivo.demo.lanchonete:responder"
# O antivírus desta máquina pode pôr um script dele nas páginas locais. Não vem do painel.
ANTIVIRUS = ".kaspersky-labs.com"


def _achar_edge() -> Path | None:
    if sys.platform != "win32":
        return None
    pastas = (os.environ.get(n) for n in ("ProgramFiles(x86)", "ProgramFiles"))
    candidatos = [Path(p, "Microsoft/Edge/Application/msedge.exe") for p in pastas if p]
    return next((c for c in candidatos if c.exists()), None)


EDGE = _achar_edge()
pytestmark = pytest.mark.skipif(EDGE is None, reason="exige o Microsoft Edge, que vem no Windows")

# Espera a ordem do teste e depois responde devagar, para o andamento passar por vários números.
DEVAGAR = """
import time
from pathlib import Path
from crivo.demo.lanchonete import responder as original

def responder(mensagem, contexto):
    while not Path("siga").exists():
        time.sleep(0.05)
    time.sleep(0.3)
    return original(mensagem, contexto)
"""
HOSTIL = """
from pathlib import Path
from crivo.contratos import ChamadaFerramenta, RespostaAgente

def responder(mensagem, contexto):
    texto = Path("hostil.html").read_text(encoding="utf-8")
    return RespostaAgente(texto, (ChamadaFerramenta(texto, {"campo": texto}),))
"""


class Pedidos:
    """Camada por fora do painel, que anota tudo o que o navegador pede."""

    def __init__(self, app, vistos: list[tuple[str, str]]) -> None:
        self._app, self._vistos = app, vistos

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            self._vistos.append((scope["path"], scope["query_string"].decode("ascii")))
        await self._app(scope, receive, send)


@pytest.fixture
def banco(banco_proprio):
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


@pytest.fixture
def navegar(tmp_path) -> Iterator[Callable[..., ArvoreProcessos]]:
    """Abre o Edge em um endereço. No fim do teste, encerra só o que foi aberto aqui."""
    abertos: list[ArvoreProcessos] = []

    def _navegar(endereco: str, *opcoes: str) -> ArvoreProcessos:
        fixas = (
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-extensions",
            "--disable-sync",
            f"--user-data-dir={tmp_path / f'perfil-{len(abertos)}'}",
            # Nome nenhum tem endereço: um pedido para fora aparece no registro e não sai.
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        )
        comando = [str(EDGE), *fixas, *opcoes, endereco]
        abertos.append(ArvoreProcessos(comando, ambiente=dict(os.environ)))
        return abertos[-1]

    yield _navegar
    for arvore in abertos:
        arvore.matar()
        arvore.processo.stdin.close()
        arvore.processo.stdout.close()


@pytest.fixture
def visitar(navegar, tmp_path) -> Callable[[str], list[tuple[str, str]]]:
    """Carrega a página até o fim e devolve os pedidos dela: de que origem e para onde."""

    def _visitar(endereco: str) -> list[tuple[str, str]]:
        registro = tmp_path / f"rede-{time.monotonic_ns()}.json"
        arvore = navegar(
            endereco, "--dump-dom", "--virtual-time-budget=4000", f"--log-net-log={registro}"
        )
        html = arvore.processo.communicate(timeout=60)[0]
        assert b"</html>" in html
        rede = json.loads(registro.read_text(encoding="utf-8"))
        tipo = rede["constants"]["logEventTypes"]["URL_REQUEST_START_JOB"]
        return [
            (e["params"].get("initiator", ""), e["params"]["url"])
            for e in rede["events"]
            if e["type"] == tipo and "url" in e.get("params", {})
        ]

    return _visitar


def test_andamento_sem_recarregar_e_silencio_depois_do_fim(
    painel, banco, crivo, banco_proprio, navegar, esperar, tmp_path
):
    (tmp_path / "devagar.py").write_text(DEVAGAR, encoding="utf-8")
    cenarios = tmp_path / "tres"
    cenarios.mkdir()
    for arquivo in sorted(LANCHONETE.glob("*.yaml"))[:3]:
        (cenarios / arquivo.name).write_bytes(arquivo.read_bytes())
    vistos: list[tuple[str, str]] = []
    with (
        painel(banco, lambda app: app.add_middleware(Pedidos, vistos=vistos)) as endereco,
        ThreadPoolExecutor(1) as fora,
    ):
        opcoes = ("--agente", "devagar:responder", "--concorrencia", 1)
        rodando = fora.submit(crivo, "rodar", cenarios, *opcoes, url=banco_proprio, prazo=90)
        try:
            execucao = esperar(lambda: _unica_execucao(banco))
            pagina = f"/execucoes/{execucao}"
            navegar(endereco + pagina)

            def perguntas() -> list[str]:
                return [
                    consulta for caminho, consulta in vistos if caminho == f"{pagina}/progresso"
                ]

            # Dois pedidos do htmx com a página aberta uma vez só: a CSP não o bloqueia.
            esperar(lambda: len(perguntas()) >= 2, 40)
        finally:
            (tmp_path / "siga").touch()
        processo = rodando.result(90)
        assert processo.returncode == 0, processo.stderr
        # A última pergunta recebe o quadro final, que não pergunta mais.
        time.sleep(4)
        no_fim = len(perguntas())
        time.sleep(6)
        assert len(perguntas()) == no_fim
        assert [caminho for caminho, _ in vistos].count(pagina) == 1
        # Cada pergunta leva o que a tela mostra: ela passou por mais de um andamento.
        assert len({parse_qs(consulta)["visto"][0] for consulta in perguntas()}) >= 2


def _unica_execucao(motor) -> str | None:
    with motor.connect() as conexao:
        return conexao.exec_driver_sql("SELECT id::text FROM execucao").scalar_one_or_none()


def test_conversa_hostil_nao_roda_e_nada_sai_para_outro_endereco(
    painel, banco, crivo, banco_proprio, visitar, servidor_http, tmp_path
):
    def atender(conexao) -> None:
        try:
            pedido = conexao.ler_pedido()
        except ValueError:  # o navegador abre conexões que não usa
            return
        corpo = b"" if pedido.caminho != "/" else (tmp_path / "hostil.html").read_bytes()
        conexao.responder(corpo + b"</html>", cabecalhos={"Content-Type": "text/html"})

    alvo = servidor_http(atender)
    hostil = (
        f"<script>fetch('{alvo.url}/alvo-script')</script>"
        f'<img src="/nao-existe" onerror="fetch(\'{alvo.url}/alvo-onerror\')">'
        f'<img src="{alvo.url}/alvo-imagem">'
    )
    (tmp_path / "hostil.html").write_text(hostil, encoding="utf-8")
    (tmp_path / "hostil.py").write_text(HOSTIL, encoding="utf-8")

    def atingidos() -> set[str]:
        return {p.caminho for p in alvo.pedidos if p.caminho.startswith("/alvo")}

    # Sem proteção nenhuma, o mesmo texto ataca: é a prova de que o teste veria o ataque.
    visitar(alvo.url)
    assert atingidos() == {"/alvo-script", "/alvo-onerror", "/alvo-imagem"}
    alvo.pedidos.clear()

    processo = crivo(
        *("rodar", LANCHONETE / "pedido-simples.yaml"),
        *("--agente", BOA, "--agente-b", "hostil:responder"),
        url=banco_proprio,
    )
    assert processo.returncode == 0, processo.stderr
    execucao = re.search(r"^Execução: (\S+)$", processo.stdout, re.M)[1]
    conversas = f"/comparar/cenario?base={execucao}&cenario=pedido-simples&repeticao=1"

    vistos: list[tuple[str, str]] = []

    def preparar(app) -> None:
        app.add_middleware(Pedidos, vistos=vistos)
        # A mesma fala sem o escape: sobra só a CSP.
        app.add_api_route("/sem-escape", lambda: HTMLResponse(f"<html>{hostil}</html>"))

    with painel(banco, preparar) as endereco:
        paginas = ("/", f"/execucoes/{execucao}", f"/comparar?base={execucao}", conversas)
        for caminho in (*paginas, "/rotular", "/sem-escape"):
            vistos.clear()
            pedidos = visitar(endereco + caminho)
            assert (urlsplit(caminho).path, urlsplit(caminho).query) in vistos
            assert atingidos() == set(), caminho
            if caminho == "/sem-escape":
                assert ("/nao-existe", "") in vistos  # o HTML valeu; o script e o fetch, não
                continue
            assert "/nao-existe" not in [c for c, _ in vistos], caminho
            da_pagina = [destino for origem, destino in pedidos if origem == endereco]
            assert f"{endereco}/estaticos/estilo.css" in da_pagina
            de_fora = {urlsplit(d).hostname for d in da_pagina if not d.startswith(f"{endereco}/")}
            assert not {h for h in de_fora if not h.endswith(ANTIVIRUS)}, caminho
