"""O comando `painel` de verdade: endereço, encerramento, erros de início e texto hostil."""

import os
import re
import socket
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from crivo.avisos import AVISO, AVISO_LLM, AVISO_ROTEIRO, escolher_aviso

LANCHONETE = Path(__file__).parents[2] / "cenarios" / "lanchonete"
DEVAGAR = """
import time
from crivo.demo.lanchonete import responder as original

def responder(mensagem, contexto):
    time.sleep(0.05)
    return original(mensagem, contexto)
"""
SEGREDO = "senha-ficticia-do-banco"
# O Python importa este arquivo ao começar: acrescenta uma página ao painel, sem mudar o comando.
PAGINA_DE_TESTE = """
from starlette.requests import Request
from crivo.painel.execucoes import rotas

@rotas.get("/teste")
def teste(request: Request):
    from crivo.painel.app import pagina
    with request.app.state.motor.connect() as conexao:
        fala = conexao.exec_driver_sql("SELECT '<script>alert(1)</script>'").scalar_one()
    return pagina(request, "erro.html", titulo="Teste", mensagem=fala, aviso=fala)
"""


def aceita(host, porta):
    with suppress(OSError), socket.create_connection((host, porta), timeout=5):
        return True
    return False


def enderecos_da_rede():
    """O desta máquina na rede, se houver uma. Nenhum pacote sai: é só a escolha da rota."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sonda, suppress(OSError):
        sonda.connect(("192.0.2.1", 9))
        return [sonda.getsockname()[0]]
    return []


def test_painel_atende_so_nesta_maquina_ate_ctrl_c(abrir_painel, tmp_path, monkeypatch):
    (tmp_path / "sitecustomize.py").write_text(PAGINA_DE_TESTE, encoding="utf-8")
    # Antes do que já houver, para o comando usar o mesmo código que o teste.
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    comando, endereco = abrir_painel("--porta", 0)

    with urllib.request.urlopen(f"{endereco}/teste", timeout=10) as resposta:  # noqa: S310
        html = resposta.read().decode("utf-8")
        assert "script-src 'self'" in resposta.headers["Content-Security-Policy"]
    assert html.count("&lt;script&gt;alert(1)&lt;/script&gt;") == 2
    assert "<script>" not in html

    porta = urlsplit(endereco).port
    assert aceita("127.0.0.1", porta)
    # 127.0.0.2 também é desta máquina: só responderia se o soquete estivesse aberto a todos.
    for outro in ("127.0.0.2", *enderecos_da_rede()):
        assert not aceita(outro, porta), outro

    comando.interromper()
    assert comando.lancador.wait(15) == 0
    assert comando.saida.endswith("Painel encerrado.\n")
    assert comando.erro == ""
    assert not aceita("127.0.0.1", porta)


def test_painel_aberto_acompanha_o_comando_rodar(
    crivo, abrir_painel, banco_proprio, esperar, tmp_path
):
    """O andamento sai das conversas que o outro processo grava, sem resultado antes do fim."""
    (tmp_path / "devagar.py").write_text(DEVAGAR, encoding="utf-8")
    _, endereco = abrir_painel("--porta", 0)

    def abrir(caminho):
        with urllib.request.urlopen(endereco + caminho, timeout=20) as resposta:  # noqa: S310
            return resposta.read().decode("utf-8")

    assert "Nenhuma execução neste banco" in abrir("/")
    with ThreadPoolExecutor(1) as fora:
        lados = ("--agente", "devagar:responder", "--agente-b", "devagar:responder")
        rodando = fora.submit(crivo, "rodar", LANCHONETE, *lados, url=banco_proprio, prazo=120)
        caminho = esperar(lambda: re.search(r"/execucoes/[0-9a-f-]{36}", abrir("/")))[0]
        contas = []

        def acabou():
            html = abrir(caminho)
            conta = re.search(r"<li>(?:Resultado parcial|Conversas): (\d+)", html)[1]
            contas.append(int(conta))
            if "hx-trigger" not in html:
                return True
            assert "Ver comparação" not in html
            assert "O resultado só aparece quando todas as conversas terminarem." in html
            return False

        esperar(acabou, 100)
        assert rodando.result(30).returncode == 0
    assert contas == sorted(contas)
    assert len(set(contas)) > 3
    assert contas[-1] == 100
    assert "Ver comparação" in abrir(caminho)


def test_porta_ocupada(crivo, abrir_painel, banco_proprio):
    _, endereco = abrir_painel("--porta", 0)
    porta = urlsplit(endereco).port
    segundo = crivo("painel", "--porta", porta, url=banco_proprio)
    assert segundo.returncode == 2
    assert segundo.stdout == ""
    assert segundo.stderr.startswith(f"Erro: A porta {porta} está ocupada")
    assert "--porta 0" in segundo.stderr
    assert "Traceback" not in segundo.stderr


def test_banco_fora_do_ar(crivo):
    url = f"postgresql+psycopg://usuario:{SEGREDO}@127.0.0.1:1/banco_ficticio"
    processo = crivo("painel", "--porta", 0, url=url)
    assert processo.returncode == 2
    assert "Não foi possível conectar ao banco" in processo.stderr
    assert "docker compose up -d --wait" in processo.stderr
    assert SEGREDO not in processo.stdout + processo.stderr
    assert "Traceback" not in processo.stderr


def test_banco_sem_migracao(crivo, motor_vazio):
    url = motor_vazio.url.render_as_string(hide_password=False)
    processo = crivo("painel", "--porta", 0, url=url)
    assert processo.returncode == 2
    assert "uv run crivo banco migrar" in processo.stderr
    assert "Traceback" not in processo.stderr


@pytest.mark.parametrize("porta", ["-1", "65536", "abc", "80a", "٨٠"])
def test_porta_invalida(crivo, porta):
    processo = crivo("painel", f"--porta={porta}")
    assert processo.returncode == 2
    assert "use um número inteiro de 0 a 65535" in processo.stderr


def test_nao_ha_opcao_para_abrir_a_outros(crivo):
    assert crivo("painel", "--host", "0.0.0.0").returncode == 2  # noqa: S104
    ajuda = " ".join(crivo("painel", "--help").stdout.split())
    assert re.findall(r"--[a-z]+", ajuda) == ["--porta", "--help"]
    assert "[padrão: 8765]" in ajuda


def test_avisos_continuam_os_mesmos():
    funcao, remoto = {"A": "modulo:funcao"}, {"A": "modulo:funcao", "B": "openai modelo em x"}
    assert escolher_aviso(funcao, simulado=True) == AVISO
    assert escolher_aviso(remoto, simulado=True) == AVISO_ROTEIRO
    assert escolher_aviso(funcao, simulado=False) == AVISO_LLM
    assert AVISO == "Modo simulado: verifica a plataforma, não mede qualidade de LLM."
    assert AVISO_ROTEIRO == (
        "Cliente por roteiro, sem LLM: as falas são fixas e não representam clientes reais."
    )
    assert AVISO_LLM == (
        "Cliente simulado por LLM: o resultado compara versões sob este simulador e não prevê o "
        "sucesso com clientes reais."
    )
