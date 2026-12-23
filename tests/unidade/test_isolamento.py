import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from crivo import isolamento
from crivo.adaptadores import AgenteFuncao, ErroConfiguracaoAgente, carregar_agente, descrever_erro
from crivo.arvore_processos import ArvoreProcessos, comando_python
from crivo.cenarios import carregar_conjunto
from crivo.contratos import ChamadaFerramenta, RespostaAgente, Turno, Uso
from crivo.conversa import conversar, derivar_semente
from crivo.isolamento import AgenteEncerrou, AgenteIsolado, TempoEsgotado
from crivo.usuario_simulado import UsuarioRoteirizado

CENARIOS = Path(__file__).parents[2] / "cenarios" / "lanchonete"
LANCHONETE = "crivo.demo.lanchonete:responder"

AGENTE = r"""
import asyncio, os, re, subprocess, sys, time
from crivo.contratos import ChamadaFerramenta, RespostaAgente, Uso


def neto():
    python = getattr(sys, "_base_executable", sys.executable)
    return subprocess.Popen([python, "-c", "import time; time.sleep(60)"]).pid


async def nunca():
    await asyncio.Event().wait()


def responder(mensagem, contexto):
    contexto.estado["ultima"] = mensagem
    match mensagem:
        case "pid":
            return str(os.getpid())
        case "neto":
            return f"{os.getpid()} {neto()}"
        case "dorme":
            time.sleep(60)
        case "laco":
            while True:
                pass
        case "corrotina":
            return nunca()
        case "regex":
            re.match(r"(a+)+$", "a" * 40 + "b")
        case "cai":
            os._exit(7)
        case "falha":
            raise ValueError("deu ruim")
        case "ctrl-c":
            raise KeyboardInterrupt
        case "print":
            print("ação no print")
            os.write(1, b"escrita direta\n")
            try:
                input()
            except EOFError:
                return "fim da entrada"
        case "uso":
            return RespostaAgente("ok", (ChamadaFerramenta("f", {"n": 1}),), Uso("m", 10, 2))
        case "partido":
            return "\ud800 ção"
        case "grande":
            return "é" * (512 * 1024)
        case "enorme":
            return "a" * (8 * 1024 * 1024)
        case "ambiente":
            return ",".join(n for n in os.environ if "CRIVO" in n or "PYVENV" in n)
        case "historico":
            return repr(contexto.historico[-1])[:200] + str(len(contexto.historico[0].texto))
    return mensagem
"""


def existe(pid):
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32")
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        processo = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not processo:
            return False
        try:
            return k32.WaitForSingleObject(processo, 0) != 0
        finally:
            k32.CloseHandle(processo)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    estado = Path(f"/proc/{pid}/stat")
    return not (estado.exists() and estado.read_text().rsplit(")", 1)[1].split()[0] == "Z")


def sumiram(pids, prazo=5.0):
    fim = time.monotonic() + prazo
    while time.monotonic() < fim:
        if not any(existe(pid) for pid in pids):
            return True
        time.sleep(0.02)
    return False


CRIADOS = []


@pytest.fixture(autouse=True)
def registrar_processos(monkeypatch):
    class Registrada(ArvoreProcessos):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            CRIADOS.append(self.processo.pid)

    monkeypatch.setattr(isolamento, "ArvoreProcessos", Registrada)


@pytest.fixture
def pasta(tmp_path, monkeypatch):
    (tmp_path / "agente_de_teste.py").write_text(AGENTE, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def criar(pasta):
    abertos = []

    def _criar(referencia="agente_de_teste:responder", **opcoes):
        agente = AgenteIsolado(referencia, **opcoes)
        abertos.append(agente)
        return agente

    yield _criar
    for agente in abertos:
        agente.matar()
        agente.fechar()


def perguntar(agente, mensagem, historico=()):
    return agente.abrir("c", 1).responder(mensagem, historico)


# Árvore de processos


def test_matar_encerra_agente_e_neto(criar):
    agente = criar()
    pids = [int(p) for p in perguntar(agente, "neto").texto.split()]
    assert all(existe(pid) for pid in pids)
    agente.matar()
    assert not existe(pids[0])
    assert sumiram(pids)
    agente.matar()


def test_fim_normal_tambem_encerra_o_neto(criar):
    agente = criar()
    pids = [int(p) for p in perguntar(agente, "neto").texto.split()]
    agente.fechar()
    assert sumiram(pids)


@pytest.mark.parametrize("ocupacao", ["pid", "regex"])
def test_morte_forcada_do_pai_encerra_agente_e_neto(pasta, ocupacao):
    codigo = (
        "import sys\n"
        "from crivo.isolamento import AgenteIsolado\n"
        "s = AgenteIsolado('agente_de_teste:responder').abrir('c', 1)\n"
        "print(s.responder('neto', ()).texto, flush=True)\n"
        f"s.responder({ocupacao!r}, ())\n"
        "sys.stdin.read()\n"
    )
    argumentos, ambiente = comando_python("x")
    pai = subprocess.Popen(  # noqa: S603
        [argumentos[0], "-c", codigo], env=ambiente, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        pids = [int(p) for p in pai.stdout.readline().split()]
        CRIADOS.extend(pids)
        assert len(pids) == 2
        assert all(existe(pid) for pid in pids)
        time.sleep(0.2)
    finally:
        pai.kill()
        pai.wait()
        pai.stdin.close()
        pai.stdout.close()
    assert sumiram(pids)


def test_print_e_input_nao_tocam_no_protocolo(criar, capfd):
    agente = criar()
    assert perguntar(agente, "print").texto == "fim da entrada"
    assert perguntar(agente, "oi").texto == "oi"
    agente.fechar()
    saida, erro = capfd.readouterr()
    assert saida == ""
    assert "no print" in erro
    assert "escrita direta" in erro


def test_agente_nao_recebe_variaveis_do_crivo(criar, monkeypatch):
    monkeypatch.setenv("CRIVO_BANCO_URL", "segredo")
    assert perguntar(criar(), "ambiente").texto == ""


# Prazo e quedas


@pytest.mark.parametrize("trava", ["dorme", "laco", "corrotina", "regex"])
def test_travamento_respeita_o_prazo_e_o_processo_e_renovado(criar, trava):
    agente = criar(tempo_turno=0.5)
    sessao = agente.abrir("c", 1)
    pid = int(sessao.responder("pid", ()).texto)
    inicio = time.monotonic()
    with pytest.raises(TempoEsgotado, match="o agente não respondeu em 0,5 s"):
        sessao.responder(trava, ())
    assert time.monotonic() - inicio < 3
    assert not existe(pid)

    inicio = time.monotonic()
    with pytest.raises(TempoEsgotado):
        sessao.responder("oi", ())
    with pytest.raises(TempoEsgotado):
        sessao.encerrar()
    assert time.monotonic() - inicio < 0.2

    assert int(perguntar(agente, "pid").texto) != pid


def test_queda_informa_o_codigo(criar):
    agente = criar()
    sessao = agente.abrir("c", 1)
    with pytest.raises(AgenteEncerrou, match="código 7"):
        sessao.responder("cai", ())
    with pytest.raises(AgenteEncerrou, match="código 7"):
        sessao.encerrar()
    assert perguntar(agente, "oi").texto == "oi"


def test_matar_de_outra_thread_desbloqueia(criar):
    agente = criar()
    sessao = agente.abrir("c", 1)
    momento = []

    def cortar():
        momento.append(time.monotonic())
        agente.matar()

    threading.Timer(0.3, cortar).start()
    with pytest.raises(AgenteEncerrou, match="encerrado pelo Crivo"):
        sessao.responder("regex", ())
    assert time.monotonic() - momento[0] < 2


def test_matar_durante_o_inicio_nao_deixa_processo(criar, monkeypatch):
    agente = criar()
    registrada = isolamento.ArvoreProcessos

    def criar_e_cortar(*args, **kwargs):
        arvore = registrada(*args, **kwargs)
        agente.matar()
        return arvore

    monkeypatch.setattr(isolamento, "ArvoreProcessos", criar_e_cortar)
    with pytest.raises(AgenteEncerrou):
        agente.iniciar()
    assert not existe(CRIADOS[-1])


def test_processo_e_reaproveitado_e_sessoes_nao_se_misturam(criar):
    agente = criar()
    primeira, segunda = agente.abrir("a", 1), agente.abrir("b", 2)
    assert primeira.responder("pid", ()).texto == segunda.responder("pid", ()).texto
    primeira.responder("um", ())
    assert segunda.encerrar() == {"ultima": "pid"}
    assert primeira.encerrar() == {"ultima": "um"}


def test_resposta_no_limite_do_prazo_nunca_derruba_o_processo_aceito(criar):
    agente = criar(tempo_turno=5)
    processo = agente.abrir("c", 1)._processo
    processo._vencer(processo._pedido, 5)
    assert processo.vivo


@pytest.mark.parametrize("tempo", [0, -1, float("nan"), float("inf")])
def test_prazo_invalido(tempo):
    with pytest.raises(ValueError, match="maior que zero"):
        AgenteIsolado(LANCHONETE, tempo_turno=tempo)


# Configuração


@pytest.mark.parametrize(
    ("referencia", "codigo"),
    [
        ("sem_formato", None),
        ("nao_existe_mesmo:f", None),
        ("alvo_a:f", "x = 1"),
        ("alvo_b:x", "x = 1"),
        ("alvo_c:f", "1 / 0"),
        ("alvo_d:f", "import sys; sys.exit(3)"),
    ],
)
def test_erros_de_configuracao_iguais_aos_do_mesmo_processo(
    criar, pasta, monkeypatch, referencia, codigo
):
    if codigo:
        (pasta / f"{referencia.partition(':')[0]}.py").write_text(codigo, encoding="utf-8")
    monkeypatch.syspath_prepend(pasta)
    with pytest.raises(ErroConfiguracaoAgente) as esperado:
        carregar_agente(referencia)
    with pytest.raises(ErroConfiguracaoAgente) as obtido:
        criar(referencia).iniciar()
    assert str(obtido.value) == str(esperado.value)


def test_importacao_que_trava_ou_cai(criar, pasta):
    (pasta / "import_lento.py").write_text("while True: pass", encoding="utf-8")
    (pasta / "import_cai.py").write_text("import os; os._exit(4)", encoding="utf-8")
    inicio = time.monotonic()
    with pytest.raises(ErroConfiguracaoAgente, match="não terminou de carregar em 0,8 s"):
        criar("import_lento:f", tempo_inicio=0.8).iniciar()
    assert time.monotonic() - inicio < 3
    with pytest.raises(ErroConfiguracaoAgente, match="código 4"):
        criar("import_cai:f").iniciar()


# Conteúdo


def test_uso_chamadas_e_texto_atravessam_o_protocolo(criar):
    agente = criar()
    assert perguntar(agente, "uso") == RespostaAgente(
        "ok", (ChamadaFerramenta("f", {"n": 1}),), Uso("m", 10, 2)
    )
    assert perguntar(agente, "partido").texto == "\ud800 ção"


def test_erros_do_agente_tem_a_mesma_descricao(criar):
    agente = criar()
    sessao = agente.abrir("c", 1)
    for mensagem, esperado in (
        ("falha", "ValueError: deu ruim"),
        ("ctrl-c", "KeyboardInterrupt: "),
    ):
        with pytest.raises(Exception) as erro:  # noqa: B017, PT011
            sessao.responder(mensagem, ())
        assert descrever_erro(erro.value) == esperado
    assert sessao.responder("oi", ()).texto == "oi"


def test_tamanhos_grandes(criar):
    agente = criar()
    sessao = agente.abrir("c", 1)
    pid = sessao.responder("pid", ()).texto
    assert len(sessao.responder("grande", ()).texto) == 512 * 1024
    chamada = ChamadaFerramenta("f", {"n": 1})
    historico = (Turno("cliente", "a" * 2**20), Turno("agente", "b", (chamada,)))
    assert sessao.responder("historico", historico).texto == f"{historico[-1]!r}{2**20}"
    with pytest.raises(Exception, match="8 MiB"):
        sessao.responder("enorme", ())
    assert sessao.responder("pid", ()).texto == pid


@pytest.mark.parametrize(
    "codigo",
    [
        "print('isto não é JSON')",
        "print('{\"ok\": {}}')",
        "print('[' * 100000)",
        "print('a' * (9 * 1024 * 1024))",
    ],
)
def test_resposta_fora_do_protocolo_encerra_o_processo(monkeypatch, codigo):
    falso = (
        "import sys\n"
        "for _ in range(2):\n"
        "    sys.stdin.readline()\n"
        "    print('{\"ok\": null}', flush=True)\n"
        f"sys.stdin.readline()\n{codigo}\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n"
    )
    argumentos, ambiente = comando_python("x")
    comando = ([argumentos[0], "-c", falso], ambiente)
    monkeypatch.setattr(isolamento, "comando_python", lambda modulo: comando)
    agente = AgenteIsolado("x:y", tempo_turno=10)
    try:
        with pytest.raises(AgenteEncerrou, match="resposta inválida"):
            perguntar(agente, "oi")
        assert not existe(CRIADOS[-1])
    finally:
        agente.fechar()


def test_lanchonete_igual_com_e_sem_isolamento(criar):
    isolado = criar(LANCHONETE)
    direto = carregar_agente(LANCHONETE)
    assert isinstance(direto, AgenteFuncao)
    cenarios = carregar_conjunto(CENARIOS)
    assert len(cenarios) == len(list(CENARIOS.glob("*.yaml")))
    for cenario in cenarios:
        semente = derivar_semente(42, cenario.id)
        resultados = [
            conversar(
                cenario,
                agente,
                UsuarioRoteirizado(cenario, semente),
                conversa_id="c",
                semente=semente,
            )
            for agente in (direto, isolado)
        ]
        assert resultados[0] == resultados[1]
        assert resultados[0].encerramento != "erro_agente"


def test_travamento_vira_erro_da_conversa(criar):
    cenario = carregar_conjunto(CENARIOS)[0]
    (Path.cwd() / "agente_preso.py").write_text(
        "def f(m, c):\n    while True: pass", encoding="utf-8"
    )
    agente = criar("agente_preso:f", tempo_turno=0.5)
    resultado = conversar(
        cenario, agente, UsuarioRoteirizado(cenario, 1), conversa_id="c", semente=1
    )
    assert resultado.encerramento == "erro_agente"
    assert resultado.erro == "TempoEsgotado: o agente não respondeu em 0,5 s"
    assert len(resultado.turnos) == 1


def test_zz_nenhum_processo_da_suite_ficou_vivo():
    assert CRIADOS
    assert sumiram(CRIADOS)
