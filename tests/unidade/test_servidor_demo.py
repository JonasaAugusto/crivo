import http.client
import json
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from crivo.adaptadores import AgenteFuncao
from crivo.agentes_remotos import criar_agente_remoto
from crivo.avaliadores import avaliar
from crivo.cenarios import carregar_conjunto
from crivo.config_remota import carregar_agente_remoto
from crivo.conversa import conversar, derivar_semente
from crivo.demo import servidor as modulo
from crivo.demo.servidor import LIMITE_CORPO, criar_servidor
from crivo.rede import Politica
from crivo.usuario_simulado import UsuarioRoteirizado

RAIZ = Path(__file__).parents[2]
CENARIOS = carregar_conjunto(RAIZ / "cenarios" / "lanchonete")


@pytest.fixture(scope="module")
def porta():
    servidor = criar_servidor(0)
    thread = threading.Thread(target=servidor.serve_forever, args=(0.05,))
    thread.start()
    yield servidor.server_port
    servidor.shutdown()
    thread.join()
    servidor.server_close()


def pedir(porta, caminho, corpo, metodo="POST", **cabecalhos):
    conexao = http.client.HTTPConnection("127.0.0.1", porta, timeout=10)
    try:
        dados = corpo if isinstance(corpo, bytes) else json.dumps(corpo).encode()
        conexao.request(metodo, caminho, dados, cabecalhos)
        resposta = conexao.getresponse()
        return resposta.status, json.loads(resposta.read())
    finally:
        conexao.close()


def turno(conversa_id, numero, mensagem):
    return {
        "versao": 1,
        "conversa_id": conversa_id,
        "semente": "1",
        "turno": numero,
        "mensagem": mensagem,
        "historico": [],
    }


def itens(resposta):
    pedido = resposta[1]["estado"]["pedido"]
    return [(item["produto"], item["quantidade"]) for item in pedido["itens"]]


def falas(*textos):
    """Mensagens do cliente, com respostas quaisquer do agente entre elas."""
    mensagens = [{"role": "system", "content": "ignorada"}]
    for texto in textos:
        mensagens += [{"role": "user", "content": texto}, {"role": "assistant", "content": "?"}]
    return {"model": "qualquer", "messages": mensagens[:-1]}


def test_so_escuta_na_propria_maquina():
    servidor = criar_servidor(0)
    try:
        assert servidor.server_address[0] == "127.0.0.1"
        with pytest.raises(OSError):  # a porta ocupada não é dividida
            criar_servidor(servidor.server_port)
    finally:
        servidor.server_close()


def test_conversas_simultaneas_nao_se_misturam(porta):
    produtos = {"a": "x-salada", "b": "batata", "c": "x-bacon", "d": "refrigerante"}
    barreira = threading.Barrier(len(produtos))
    finais = {}

    def conversar(nome, produto):
        for numero in range(1, 6):
            barreira.wait(10)
            finais[nome] = pedir(porta, "/responder", turno(nome, numero, f"quero 1 {produto}"))

    threads = [threading.Thread(target=conversar, args=par) for par in produtos.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert {nome: itens(final) for nome, final in finais.items()} == {
        nome: [(produto, 5)] for nome, produto in produtos.items()
    }


def test_turno_1_recomeca_a_conversa(porta):
    pedir(porta, "/responder", turno("r", 1, "quero 1 batata"))
    assert itens(pedir(porta, "/responder", turno("r", 1, "quero 1 x-bacon"))) == [("x-bacon", 1)]


def test_guarda_no_maximo_as_conversas_do_limite(porta, monkeypatch):
    monkeypatch.setattr(modulo, "MAXIMO_CONVERSAS", 2)
    for nome in ("um", "dois"):
        pedir(porta, "/responder", turno(nome, 1, "quero 1 batata"))
    pedir(porta, "/responder", turno("um", 2, "quero 1 batata"))
    pedir(porta, "/responder", turno("tres", 1, "quero 1 batata"))
    # "dois" era a parada há mais tempo.
    assert pedir(porta, "/responder", turno("dois", 2, "quero 1 batata"))[0] == 409
    assert itens(pedir(porta, "/responder", turno("um", 3, "quero 1 batata"))) == [("batata", 3)]


def test_limite_padrao_de_conversas():
    assert modulo.MAXIMO_CONVERSAS == 1000


@pytest.mark.parametrize(
    ("caminho", "corpo", "codigo"),
    [
        ("/responder", b"x" * (LIMITE_CORPO + 1), 413),
        ("/responder", b"{segredo-do-corpo", 400),
        ("/responder", b"[" * 100_000, 400),
        ("/responder", b"\xff", 400),
        ("/responder", [], 400),
        ("/responder", {"mensagem": "Oi"}, 400),
        ("/responder", turno("x", 0, "Oi"), 400),
        ("/responder", turno("x", True, "Oi"), 400),
        ("/responder", turno(1, 1, "Oi"), 400),
        ("/responder", turno("x", 1, None), 400),
        ("/responder", turno("x", 1, "Oi") | {"semente": 1}, 400),
        ("/v1/chat/completions", [], 400),
        ("/v1/chat/completions", {"messages": []}, 400),
        ("/v1/chat/completions", {"messages": ["Oi"]}, 400),
        ("/v1/chat/completions", {"messages": [{"role": "user"}]}, 400),
        ("/v1/chat/completions", {"messages": [{"role": "system", "content": "Oi"}]}, 400),
        ("/v1/chat/completions", falas("Oi") | {"stream": True}, 400),
        ("/v1", {}, 404),
        ("/", {}, 404),
        ("/responder/", {}, 404),
        ("/responder?x=segredo-do-corpo", {}, 404),
    ],
)
def test_pedido_invalido_e_recusado_sem_log(porta, capfd, caminho, corpo, codigo):
    status, resposta = pedir(porta, caminho, corpo)
    assert status == codigo
    assert resposta.keys() == {"erro"}
    assert "segredo-do-corpo" not in str(resposta)
    assert capfd.readouterr() == ("", "")


def test_outras_recusas(porta):
    assert pedir(porta, "/responder", b"", metodo="GET")[0] == 404
    assert pedir(porta, "/responder", b"{}", **{"Content-Length": "muito"})[0] == 400


def test_corpo_no_limite_e_aceito(porta):
    dados = json.dumps(turno("limite", 1, "Oi")).encode()
    assert pedir(porta, "/responder", dados.ljust(LIMITE_CORPO))[0] == 200


def test_mensagem_valida_nao_vai_para_o_log(porta, capfd):
    assert pedir(porta, "/responder", turno("log", 1, "quero 1 batata"))[0] == 200
    assert capfd.readouterr() == ("", "")


def test_falha_interna_mostra_so_o_tipo(porta, capfd, monkeypatch):
    def quebrar(mensagem, contexto):
        raise RuntimeError(mensagem)

    monkeypatch.setattr(modulo, "responder", quebrar)
    with pytest.raises(http.client.RemoteDisconnected):
        pedir(porta, "/responder", turno("q", 1, "segredo-do-corpo"))
    assert capfd.readouterr() == ("", "Falha ao atender um pedido: RuntimeError\n")


def test_openai_refaz_o_atendimento_a_cada_pedido(porta):
    pedido = falas("quero 1 batata", "quero 1 x-bacon")
    respostas = [pedir(porta, "/v1/chat/completions", pedido) for _ in range(2)]
    for status, corpo in respostas:
        assert status == 200
        assert itens((status, corpo["crivo"])) == [("batata", 1), ("x-bacon", 1)]
        # Só as chamadas do último turno.
        assert "batata" not in str(corpo["crivo"]["chamadas"])
        assert "x-bacon" in str(corpo["crivo"]["chamadas"])
        assert corpo["model"] == "lanchonete-ficticia"
        assert "usage" not in corpo


@pytest.mark.parametrize("base", [1, 42])
@pytest.mark.parametrize("cenario", CENARIOS, ids=lambda cenario: cenario.id)
def test_os_tres_caminhos_dao_o_mesmo_resultado(porta, cenario, base):
    """Compara textos, chamadas, estado final, encerramento e vereditos por inteiro."""
    semente = derivar_semente(base, cenario.id)

    def rodar(agente):
        usuario = UsuarioRoteirizado(cenario, semente)
        nome = f"{cenario.id}:{base}"
        resultado = conversar(cenario, agente, usuario, conversa_id=nome, semente=semente)
        return resultado, avaliar(cenario, resultado)

    esperado = rodar(AgenteFuncao(modulo.responder))
    assert {veredito.resultado for veredito in esperado[1]} == {"passou"}
    for arquivo in ("lanchonete-http.yaml", "lanchonete-openai.yaml"):
        config = carregar_agente_remoto(RAIZ / "exemplos" / arquivo)
        config = replace(config, url=config.url.replace(":8010", f":{porta}"))
        agente = criar_agente_remoto(config, politica=Politica(), tempo_turno=10)
        agente.iniciar()
        assert rodar(agente) == esperado, arquivo


COMANDO = [sys.executable, "-m", "crivo.demo.servidor"]


def test_ctrl_c_encerra_com_codigo_zero(tmp_path):
    opcoes = {}
    if sys.platform == "win32":
        import ctypes

        # Como em tests/banco/conftest.py: o sinal vai a um console próprio, e não ao do pytest.
        ctypes.WinDLL("kernel32").SetConsoleCtrlHandler(None, False)
        opcoes["creationflags"] = subprocess.CREATE_NEW_CONSOLE
        opcoes["startupinfo"] = subprocess.STARTUPINFO(
            dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE
        )
    saida, erro = tmp_path / "saida.txt", tmp_path / "erro.txt"
    with saida.open("wb") as arquivo_saida, erro.open("wb") as arquivo_erro:
        processo = subprocess.Popen(  # noqa: S603
            [*COMANDO, "--porta", "0"], stdout=arquivo_saida, stderr=arquivo_erro, **opcoes
        )
    try:
        limite = time.monotonic() + 20
        while "Ctrl+C" not in saida.read_text(encoding="utf-8"):
            assert processo.poll() is None and time.monotonic() < limite, erro.read_text()
            time.sleep(0.05)
        linhas = saida.read_text(encoding="utf-8").splitlines()
        porta = int(linhas[0].rpartition(":")[2].removesuffix("/responder"))
        assert linhas[0] == f"HTTP do Crivo: http://127.0.0.1:{porta}/responder"
        assert linhas[1] == f"API compatível com OpenAI: http://127.0.0.1:{porta}/v1"
        assert pedir(porta, "/responder", turno("c", 1, "Oi"))[0] == 200
        if sys.platform == "win32":
            ajudante = RAIZ / "tests" / "banco" / "enviar_ctrl_c.py"
            comando = [sys.executable, str(ajudante), str(processo.pid)]
            subprocess.run(comando, check=True, timeout=10)  # noqa: S603
        else:
            processo.send_signal(signal.SIGINT)
        assert processo.wait(10) == 0
    finally:
        if processo.poll() is None:
            processo.kill()
            processo.wait(10)
    assert "Servidor encerrado." in saida.read_text(encoding="utf-8")
    assert erro.read_text(encoding="utf-8") == ""


def test_porta_ocupada_ou_invalida_tem_aviso(porta):
    casos = {str(porta): f"Não foi possível usar a porta {porta}.", "70000": "--porta"}
    for valor, aviso in casos.items():
        fim = subprocess.run(  # noqa: S603
            [*COMANDO, "--porta", valor], capture_output=True, encoding="utf-8", timeout=30
        )
        assert fim.returncode != 0
        assert aviso in fim.stderr
        assert "Traceback" not in fim.stderr
