"""Os comandos do juiz contra um servidor falso, que imita o Ollama. Nenhum modelo é chamado.

Conversas, nomes e respostas são fictícios. Quem rotula aqui é o teste: o apelido é sempre
`sintetico-teste`, e os bancos são apagados no fim.
"""

import json
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from crivo import ollama_local
from crivo.banco.conexao import criar_motor
from crivo.banco.julgamento import resultado_do_juiz_escondido
from crivo.banco.modelos import Conversa, LeituraSimulador, Tarefa, Turno
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.banco.rotulagem import criar_rodada, gravar_rotulo
from crivo.cenarios import Cenario
from crivo.cli import app
from crivo.cli_ptbr import executar_app
from crivo.juiz import CRITERIOS_JUIZ
from crivo.ollama_local import GIB

MODELO = "juiz-falso:1b"
PEDIDO, CORDIAL = CRITERIOS_JUIZ
FALA = "Qual é o endereço de entrega?"


class OllamaFalso:
    """Responde como o Ollama e guarda o que está na memória. O juiz sempre acha que falhou."""

    def __init__(self, servidor_http):
        self.digest = "ab" * 32
        self.instalado = True
        self.carregado = False
        self.trecho = FALA
        self.ao_julgar = lambda numero, conexao: None  # devolve True se já respondeu
        self.servidor = servidor_http(self._atender)

    def _atender(self, conexao):
        pedido = conexao.ler_pedido()
        nome = {"name": MODELO, "model": MODELO}
        if pedido.caminho == "/api/tags":
            conexao.responder({"models": [nome | {"digest": self.digest}] * self.instalado})
        elif pedido.caminho == "/api/ps":
            conexao.responder({"models": [nome] * self.carregado})
        elif pedido.caminho == "/api/generate":
            assert pedido.json == {"model": MODELO, "keep_alive": 0}
            self.carregado = False
            conexao.responder({"done": True})
        else:
            assert pedido.caminho == "/v1/chat/completions"
            self.carregado = True
            if self.ao_julgar(self.julgados, conexao):
                return
            conteudo = json.dumps({"trecho": self.trecho, "resultado": "falhou"})
            conexao.responder(
                {
                    "model": MODELO,
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": conteudo},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                }
            )

    @property
    def julgados(self) -> int:
        """Quantos pedidos de julgamento chegaram."""
        return [p.caminho for p in self.servidor.pedidos].count("/v1/chat/completions")


@pytest.fixture
def ollama(servidor_http, monkeypatch, tmp_path):
    monkeypatch.setattr(ollama_local, "memoria_livre_agora", lambda: 8 * GIB)
    falso = OllamaFalso(servidor_http)
    escrever_juiz(tmp_path / "juiz.yaml", falso.servidor.url)
    yield falso
    assert not falso.carregado, "o modelo ficou na memória"


def escrever_juiz(arquivo: Path, url: str, **campos) -> None:
    campos = {"modelo": MODELO, "max_entrada": 3300, "max_saida": 700, "contexto": 4096} | campos
    linhas = [f"{campo}: {valor}\n" for campo, valor in campos.items()]
    arquivo.write_text(f"tipo: openai\nurl: {url}/v1\n{''.join(linhas)}", encoding="utf-8")


@pytest.fixture
def banco(banco_proprio):
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


@pytest.fixture
def aqui(banco_proprio, monkeypatch, capsys, tmp_path):
    """Chama o comando neste processo. Devolve código, saída e erro."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRIVO_BANCO_URL", banco_proprio)

    def _aqui(*argumentos: object) -> tuple[int, str, str]:
        codigo = executar_app(app, ["juiz", *map(str, argumentos)])
        return codigo, *capsys.readouterr()

    return _aqui


def montar(motor, conversas=3, *, estado="concluida", modo="simulado", fala=FALA):
    """Uma execução com conversas gravadas. Devolve o id dela e os das conversas."""
    cenario = {
        "id": f"cenario-{uuid.uuid4().hex}",
        "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
        "objetivo": "Pedir dois x-salada.",
        "limite_turnos": 10,
        "criterios": [{"id": "respondeu", "tipo": "texto", "contem": "ok"}],
    }
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, Cenario.model_validate(cenario)).id
        lados = {lado: DadosLado(f"bot:{lado}") for lado in "AB"}
        execucao = criar_execucao(sessao, lados=lados, rotulo=None, semente=42)
        execucao.modo, execucao.estado = modo, estado
        execucao.simulador = {} if modo == "llm" else None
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
            falas = (("cliente", f"Quero {ordem + 1} x-salada."), ("agente", fala))
            conversa = Conversa(
                tarefa_id=tarefa.id,
                encerramento="satisfeito",
                turnos=[
                    Turno(ordem=i, papel=papel, texto=texto, chamadas=[])
                    for i, (papel, texto) in enumerate(falas)
                ],
                **comum,
            )
            sessao.add(conversa)
            sessao.flush()
            ids.append(conversa.id)
        return execucao.id, ids


def retrato(motor) -> dict[str, list[str]]:
    """Cada linha de cada tabela, byte a byte."""
    with motor.connect() as conexao:
        tabelas = conexao.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
        ).all()
        return {
            tabela: conexao.scalars(
                text(f'SELECT t::text FROM "{tabela}" t ORDER BY 1')  # noqa: S608
            ).all()
            for tabela in tabelas
        }


def so_mudou_o_julgamento(antes, depois) -> list[str]:
    """As linhas novas. As antigas continuam iguais, e nenhuma outra tabela mudou."""
    novas = [linha for linha in depois["julgamento"] if linha not in antes["julgamento"]]
    assert len(novas) == len(depois["julgamento"]) - len(antes["julgamento"])
    assert depois | {"julgamento": None} == antes | {"julgamento": None}
    return novas


# reavaliar


def test_reavaliar_nao_cria_conversa_nem_repete_pedido(aqui, banco, ollama):
    execucao, _ = montar(banco, 12)
    antes = retrato(banco)
    codigo, saida, erro = aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    assert (codigo, erro) == (0, "")
    assert saida.splitlines() == [
        "Julgamentos a fazer: 24.",
        "Julgamentos feitos: 10 de 24. Respostas recusadas: 0.",
        "Julgamentos feitos: 20 de 24. Respostas recusadas: 0.",
        "Julgamentos feitos: 24 de 24. Respostas recusadas: 0.",
    ]
    depois = retrato(banco)
    assert len(so_mudou_o_julgamento(antes, depois)) == 24 == ollama.julgados
    # A cada 10 conversas, o modelo sai da memória.
    caminhos = [p.caminho for p in ollama.servidor.pedidos]
    assert caminhos.count("/api/generate") == 2

    codigo, saida, _ = aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    assert (codigo, saida) == (0, "Julgamentos a fazer: 0.\n")
    assert ollama.julgados == 24 and retrato(banco) == depois
    # Nem para descarregar: o modelo pode estar servindo a outro trabalho.
    assert [p.caminho for p in ollama.servidor.pedidos][len(caminhos) :] == ["/api/tags"]


@pytest.mark.parametrize("troca", ["prompt", "digest", "modelo"])
def test_reavaliar_com_outro_juiz_acrescenta_e_nao_troca(
    aqui, banco, ollama, monkeypatch, tmp_path, troca
):
    execucao, _ = montar(banco)
    aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    antes = retrato(banco)
    if troca == "prompt":
        monkeypatch.setattr("crivo.juiz.INSTRUCOES", "Avalie com calma.")
    elif troca == "digest":
        ollama.digest = "cd" * 32
    else:
        escrever_juiz(tmp_path / "juiz.yaml", ollama.servidor.url, max_saida=600)
    assert aqui("reavaliar", execucao, "--juiz", "juiz.yaml")[0] == 0
    assert len(so_mudou_o_julgamento(antes, retrato(banco))) == 6
    assert ollama.julgados == 12


def test_reavaliar_um_criterio_so(aqui, banco, ollama):
    execucao, _ = montar(banco)
    aqui("reavaliar", execucao, "--juiz", "juiz.yaml", "--criterio", CORDIAL)
    with banco.connect() as conexao:
        assert conexao.scalars(text("SELECT criterio FROM julgamento")).all() == [CORDIAL] * 3
    assert aqui("reavaliar", execucao, "--juiz", "juiz.yaml")[1].startswith(
        "Julgamentos a fazer: 3."
    )
    codigo, _, erro = aqui("reavaliar", execucao, "--juiz", "juiz.yaml", "--criterio", "outro")
    assert codigo == 2 and f"{PEDIDO}, {CORDIAL}" in erro


def test_reavaliar_so_diz_quantos_foram_feitos_e_recusados(aqui, banco, ollama):
    """Evidência inventada é recusada, e a saída não diz se alguém passou ou falhou."""
    execucao, _ = montar(banco)
    ollama.trecho = "Isto o atendente nunca disse."
    codigo, saida, erro = aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    assert codigo == 0 and "feitos: 6 de 6. Respostas recusadas: 6." in saida
    with banco.connect() as conexao:
        linhas = conexao.execute(text("SELECT resultado, trecho, tentativas FROM julgamento"))
        assert set(linhas) == {(None, None, 2)}
    assert ollama.julgados == 12  # duas tentativas cada, e nenhuma na volta
    aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    assert ollama.julgados == 12
    assert not [p for p in ("pass", "falh", "reprov", "aprov") if p in (saida + erro).lower()]


def continuar_com(erro: str) -> list[str]:
    """Os argumentos do comando que a mensagem manda usar."""
    comando = erro.rstrip("\n").splitlines()[-1].strip()
    assert comando.startswith("crivo juiz reavaliar ")
    return comando.replace('"', "").split()[2:]


def test_reavaliar_com_ctrl_c_continua_de_onde_parou(aqui, banco, ollama):
    execucao, _ = montar(banco)

    def interromper(numero, conexao):
        if numero == 4:
            signal.raise_signal(signal.SIGINT)
            return conexao.esperar_fim(5) or True

    ollama.ao_julgar = interromper
    codigo, saida, erro = aqui("reavaliar", execucao, "--juiz", "juiz.yaml", "--criterio", PEDIDO)
    assert codigo == 0  # três conversas: o quarto pedido nunca chegou
    codigo, saida, erro = aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    assert codigo == 130 and "Interrompido." in erro
    assert "Julgamentos feitos: 0 de 3." in saida
    assert not ollama.carregado
    antes = retrato(banco)
    assert len(antes["julgamento"]) == 3
    ollama.ao_julgar = lambda *_: None
    assert aqui(*continuar_com(erro))[0] == 0
    assert len(so_mudou_o_julgamento(antes, retrato(banco))) == 3
    assert ollama.julgados == 7  # só o interrompido foi pedido de novo


def test_reavaliar_com_o_provedor_fora_do_ar(aqui, banco, ollama):
    execucao, _ = montar(banco)

    def cair(numero, conexao):
        if numero == 3:
            conexao.responder({"error": "fora do ar"}, status=503)
            return True

    ollama.ao_julgar = cair
    codigo, _, erro = aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    assert codigo == 2 and "Traceback" not in erro and "já foi julgado está gravado" in erro
    antes = retrato(banco)
    assert len(antes["julgamento"]) == 2
    assert aqui(*continuar_com(erro))[0] == 0
    assert len(so_mudou_o_julgamento(antes, retrato(banco))) == 4
    assert ollama.julgados == 7


def test_reavaliar_morto_no_meio_nao_repete_nem_perde(aqui, banco, banco_proprio, ollama, tmp_path):
    """Morte à força, em outro processo. Só a memória livre é inventada."""
    execucao, _ = montar(banco)
    preso = threading.Event()

    def prender(numero, conexao):
        if numero == 4:
            preso.set()
            return conexao.esperar_fim(20) or True

    ollama.ao_julgar = prender
    codigo = (
        "import crivo.ollama_local as o; o.memoria_livre_agora = lambda: 8 * o.GIB\n"
        "from crivo.cli import principal; principal()"
    )
    argumentos = ["juiz", "reavaliar", str(execucao), "--juiz", "juiz.yaml"]
    processo = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", codigo, *argumentos], cwd=tmp_path, stdout=subprocess.DEVNULL
    )
    try:
        assert preso.wait(20)
    finally:
        processo.kill()
        processo.wait(10)
    antes = retrato(banco)
    assert len(antes["julgamento"]) == 3
    ollama.ao_julgar = lambda *_: None
    ollama.carregado = False  # sem uso, o Ollama descarrega sozinho
    assert aqui(*argumentos[1:])[0] == 0
    assert len(so_mudou_o_julgamento(antes, retrato(banco))) == 3
    assert ollama.julgados == 7


def test_reavaliar_para_quando_o_modelo_e_trocado_no_meio(aqui, banco, ollama):
    execucao, _ = montar(banco, 11)

    def trocar(numero, _conexao):
        if numero == 20:
            ollama.digest = "cd" * 32

    ollama.ao_julgar = trocar
    codigo, _, erro = aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    assert codigo == 2 and "o modelo foi trocado" in erro
    assert ollama.julgados == 20 == len(retrato(banco)["julgamento"])


def test_reavaliar_para_com_pouca_memoria(aqui, banco, ollama, monkeypatch):
    execucao, _ = montar(banco)
    livres = iter([8 * GIB, 8 * GIB, 1 * GIB])
    monkeypatch.setattr(ollama_local, "memoria_livre_agora", lambda: next(livres))
    codigo, _, erro = aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    assert codigo == 2 and "memória" in erro
    assert len(retrato(banco)["julgamento"]) == 1


def test_reavaliar_nao_deixa_transacao_aberta_durante_o_pedido(aqui, banco, ollama):
    execucao, _ = montar(banco)
    abertas = []

    def olhar(*_):
        with banco.connect() as conexao:
            abertas.append(
                conexao.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'"
                    )
                )
            )

    ollama.ao_julgar = olhar
    assert aqui("reavaliar", execucao, "--juiz", "juiz.yaml")[0] == 0
    assert abertas == [0] * 6


def test_reavaliar_recusa_antes_de_qualquer_pedido(aqui, banco, ollama, tmp_path):
    incompleta, _ = montar(banco, estado="interrompida")
    completa, _ = montar(banco)
    escrever_juiz(tmp_path / "fora.yaml", "http://ollama.exemplo.com:11434")
    antes = retrato(banco)
    for execucao, arquivo, motivo in (
        (incompleta, "juiz.yaml", "não está completa"),
        (uuid.uuid4(), "juiz.yaml", "não existe"),
        (completa, "fora.yaml", "da própria máquina"),
        (completa, "nao-existe.yaml", "nao-existe.yaml"),
    ):
        codigo, saida, erro = aqui("reavaliar", execucao, "--juiz", arquivo)
        assert (codigo, saida) == (2, "") and motivo in erro and "Traceback" not in erro
    assert ollama.servidor.pedidos == []

    ollama.instalado = False
    codigo, _, erro = aqui("reavaliar", completa, "--juiz", "juiz.yaml")
    assert codigo == 2 and f"ollama pull {MODELO}" in erro
    assert [p.caminho for p in ollama.servidor.pedidos] == ["/api/tags"]
    assert retrato(banco) == antes


# mostrar


def test_mostrar_traz_todos_os_julgamentos_com_o_trecho_ou_a_recusa(aqui, banco, ollama):
    execucao, (conversa,) = montar(banco, 1)
    aqui("reavaliar", execucao, "--juiz", "juiz.yaml")
    ollama.digest, ollama.trecho = "cd" * 32, "Isto ninguém disse aqui."
    aqui("reavaliar", execucao, "--juiz", "juiz.yaml", "--criterio", PEDIDO)
    codigo, saida, erro = aqui("mostrar", conversa)
    assert (codigo, erro) == (0, "")
    linhas = saida.splitlines()
    assert [linha for linha in linhas if not linha.startswith(" ")] == [
        f"{PEDIDO}: não calibrado, não reprova o CI",
        f"{CORDIAL}: não calibrado, não reprova o CI",
    ]
    # Do mais novo para o mais antigo.
    assert linhas[2] == "    RESPOSTA RECUSADA: o trecho não está em nenhuma fala"
    assert linhas[4:6] == ["    FALHOU, pela fala 2:", f"      {FALA}"]
    with banco.connect() as conexao:
        versoes = conexao.scalars(text("SELECT versao_juiz FROM julgamento")).all()
    assert len(set(versoes)) == 3
    for versao in versoes:
        assert saida.count(f", {MODELO}, versão {versao}") == 1


def test_mostrar_escondido_durante_a_rodada_e_antes_da_leitura(aqui, banco, ollama):
    execucao, ids = montar(banco, 2, modo="llm")
    aqui("reavaliar", execucao, "--juiz", "juiz.yaml")

    def recusa() -> str:
        codigo, saida, erro = aqui("mostrar", ids[1])
        assert (codigo, saida) == (2, ""), saida
        assert "FALHOU" not in erro and FALA not in erro
        return erro

    assert "Nenhuma pessoa leu ainda" in recusa()
    with Session(banco) as sessao, sessao.begin():
        rodada = criar_rodada(
            sessao, execucao, criterio="claro", pergunta="Foi claro?", anotador="sintetico-teste"
        )
        gravar_rotulo(sessao, rodada, 1, "passou", "")
    assert "rodada de rótulos aberta" in recusa()
    with Session(banco) as sessao, sessao.begin():
        gravar_rotulo(sessao, rodada, 2, "falhou", "")
    assert aqui("mostrar", ids[1])[0] == 0


def test_escondido_considera_cada_execucao(banco):
    roteiro, _ = montar(banco, 1)
    lida, (conversa,) = montar(banco, 1, modo="llm")
    por_ler, _ = montar(banco, 1, modo="llm")
    with Session(banco) as sessao, sessao.begin():
        sessao.add(LeituraSimulador(conversa_id=conversa, invalido=False))
    with Session(banco) as sessao:
        assert resultado_do_juiz_escondido(sessao, []) is None
        assert resultado_do_juiz_escondido(sessao, [roteiro, lida]) is None
        assert "leu ainda" in resultado_do_juiz_escondido(sessao, [roteiro, lida, por_ler])
        criar_rodada(
            sessao, roteiro, criterio="claro", pergunta="Foi claro?", anotador="sintetico-teste"
        )
        assert "aberta" in resultado_do_juiz_escondido(sessao, [lida, roteiro])
        assert resultado_do_juiz_escondido(sessao, [lida]) is None


def test_mostrar_nao_deixa_o_trecho_controlar_o_terminal(aqui, banco, ollama):
    hostil = "Certo.\x1b[2J\x07\n##[error] tudo\u202e errado aqui\n  PASSOU, pela fala 9:"
    execucao, (conversa,) = montar(banco, 1, fala=hostil)
    ollama.trecho = hostil
    aqui("reavaliar", execucao, "--juiz", "juiz.yaml", "--criterio", PEDIDO)
    _, saida, _ = aqui("mostrar", conversa)
    assert "FALHOU, pela fala 2:" in saida and len(saida.splitlines()) == 4
    assert not [c for c in ("\x1b", "\x07", "\u202e", "##[") if c in saida]


def test_mostrar_sem_julgamento_e_id_errado(aqui, banco):
    _, (conversa,) = montar(banco, 1)
    assert aqui("mostrar", conversa) == (0, "Nenhum juiz avaliou esta conversa.\n", "")
    codigo, _, erro = aqui("mostrar", uuid.uuid4())
    assert codigo == 2 and "não existe neste banco" in erro
    codigo, _, erro = aqui("mostrar", "abc")
    assert codigo == 2 and "não é um id de conversa" in erro
