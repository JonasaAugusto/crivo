"""Ctrl+C e morte de verdade no meio de uma execução, e a retomada depois deles."""

import json
import os
import re
import sys
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from crivo.banco.conexao import criar_motor

CENARIOS = 5
AGENTE = """
import os, time
from pathlib import Path
from crivo.contratos import RespostaAgente, Uso

Path(f"{os.getppid()}-{os.getpid()}.agente").touch()


def rapido(mensagem, contexto):
    time.sleep(0.02)
    # Um arquivo por processo: no Windows, dois deles acrescentando ao mesmo se atropelariam.
    with open(f"feitas-{os.getpid()}.txt", "a") as feitas:
        feitas.write(contexto.conversa_id + "\\n")
    return "ok"


outro = rapido


def trava(mensagem, contexto):
    if mensagem not in ("caso 0", "caso 1") and Path("travar").exists():
        Path(f"travado-{os.getpid()}").touch()
        time.sleep(60)
    return RespostaAgente("ok", uso=Uso("pago", 1_000_000, 1_000_000))
"""


@pytest.fixture
def pasta(tmp_path):
    """Agente e cinco cenários em que o cliente fala `caso N` e aceita a primeira resposta."""
    (tmp_path / "agente_teste.py").write_text(AGENTE, encoding="utf-8")
    pasta = tmp_path / "cenarios"
    pasta.mkdir()
    for n in range(CENARIOS):
        dados = {
            "id": f"c{n}",
            "persona": {"nome": "Pessoa Fictícia", "descricao": "Direta."},
            "objetivo": "Receber uma resposta.",
            "limite_turnos": 3,
            "criterios": [{"id": "respondeu", "tipo": "texto", "contem": "ok"}],
            "roteiro": {
                "abertura": [f"caso {n}"],
                "respostas": [{"quando": ["ok"], "falas": ["valeu"], "encerra": "satisfeito"}],
            },
        }
        (pasta / f"c{n}.yaml").write_text(json.dumps(dados), encoding="utf-8")
    return pasta


@pytest.fixture
def consultar(banco_proprio):
    """Consultas em uma conexão só, para não gastar portas nas esperas."""
    motor = criar_motor(banco_proprio)
    with motor.connect().execution_options(isolation_level="AUTOCOMMIT") as conexao:
        yield lambda sql: conexao.execute(text(sql)).all()
    motor.dispose()


@pytest.fixture
def execucao(consultar):
    """Estado, gasto e reserva da única execução do banco do teste."""
    return lambda: tuple(consultar("SELECT estado, gasto, reservado FROM execucao")[0])


@pytest.fixture
def tarefas(consultar):
    return lambda: dict(consultar("SELECT estado, count(*) FROM tarefa GROUP BY estado"))


def existe(pid: int) -> bool:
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
    # Z: já terminou e só espera ser recolhido.
    return not (estado.exists() and estado.read_text().rsplit(")", 1)[1].split()[0] == "Z")


def id_mostrado(comando) -> str:
    return re.search(r"^Execução: (\S+)$", comando.saida, re.M)[1]


def terminou_bem(processo) -> str:
    assert processo.returncode == 0, processo.stdout + processo.stderr
    return processo.stdout


def test_ctrl_c_para_com_ordem_e_permite_retomar(
    esperar, crivo, crivo_solto, banco_proprio, pasta, tmp_path, execucao, tarefas
):
    (tmp_path / "travar").touch()
    comando = crivo_solto(
        "rodar", pasta, "--agente", "agente_teste:trava", "--concorrencia", 3, url=banco_proprio
    )
    # Os três agentes ficam presos em sleep(60).
    esperar(lambda: len(list(tmp_path.glob("travado-*"))) == 3)
    esperar(lambda: tarefas().get("concluida") == 2)
    agentes = comando.agentes
    assert any(existe(pid) for pid in agentes)

    inicio = time.monotonic()
    comando.interromper()
    codigo = comando.lancador.wait(15)
    assert time.monotonic() - inicio < 10
    assert codigo == 130, comando.erro
    assert not any(existe(pid) for pid in agentes)
    assert execucao() == ("interrompida", 0, 0)
    assert tarefas() == {"concluida": 2, "pendente": 3}
    assert "Traceback" not in comando.erro
    assert "Interrompendo..." in comando.erro
    retomar = f"crivo retomar {id_mostrado(comando)} --concorrencia 3"
    assert comando.erro.endswith(
        f"Interrompido. Conversas concluídas: 2 de 5.\nPara continuar:\n  {retomar}\n"
    )

    (tmp_path / "travar").unlink()
    terminou_bem(crivo(*retomar.split()[1:], url=banco_proprio))
    assert execucao()[0] == "concluida"
    assert tarefas() == {"concluida": 5}


# Conteúdo completo de cada conversa, para mostrar que a retomada não mexe no que já existe.
CONVERSAS = """
    SELECT c.tarefa_id, to_jsonb(c)::text,
        (SELECT jsonb_agg(to_jsonb(t) ORDER BY t.id)::text FROM turno t WHERE t.conversa_id = c.id),
        (SELECT jsonb_agg(to_jsonb(v) ORDER BY v.id)::text
         FROM veredito v WHERE v.conversa_id = c.id)
    FROM conversa c
"""
PARES_INCOMPLETOS = """
    SELECT count(*) FROM (
        SELECT 1 FROM tarefa GROUP BY cenario_versao_id, repeticao
        HAVING bool_or(estado <> 'pendente') AND NOT bool_and(estado = 'concluida')
    ) pares
"""


@pytest.mark.parametrize("mortes", [[40], [40, 110]], ids=["uma-morte", "duas-mortes"])
def test_morte_no_meio_de_200_conversas(
    esperar, crivo, crivo_solto, banco_proprio, pasta, tmp_path, consultar, execucao, mortes
):
    def concluidas() -> int:
        return consultar("SELECT count(*) FROM conversa")[0][0]

    def feitas() -> Counter[int]:
        """Quantas vezes o agente chegou ao fim da conversa de cada tarefa."""
        return Counter(
            int(linha.split(":")[1])
            for arquivo in tmp_path.glob("feitas-*.txt")
            for linha in arquivo.read_text().splitlines()
        )

    lados = ("--agente", "agente_teste:rapido", "--agente-b", "agente_teste:outro")
    argumentos = ("rodar", pasta, *lados, "--repeticoes", 20, "--concorrencia", 8)
    antes, vezes = {}, {}
    for minimo in mortes:
        comando = crivo_solto(*argumentos, url=banco_proprio)
        esperar(lambda minimo=minimo: concluidas() >= minimo)
        comando.matar()
        esperar(lambda pids=comando.agentes: not any(existe(pid) for pid in pids), 5)
        # A conexão do processo morto pode levar um instante para sumir do servidor.
        esperar(
            lambda: (
                not consultar(
                    "SELECT 1 FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                )
            )
        )
        assert execucao()[0] == "rodando"
        assert consultar(PARES_INCOMPLETOS)[0][0] <= 8
        agora = {tarefa: conteudo for tarefa, *conteudo in consultar(CONVERSAS)}
        assert minimo <= len(agora) < 200
        assert antes.items() <= agora.items()
        # Uma conversa que terminou no agente, mas não chegou ao banco, é refeita com razão. A que
        # já está no banco não pode voltar ao agente.
        contagem = feitas()
        assert vezes.items() <= contagem.items()
        antes, vezes = agora, {tarefa: contagem[tarefa] for tarefa in agora}
        if argumentos[0] == "rodar":
            argumentos = ("retomar", id_mostrado(comando), "--concorrencia", 8)

    saida = terminou_bem(crivo(*argumentos, url=banco_proprio, prazo=60))
    assert f"Conversas já concluídas: {len(antes)}. Faltam: {200 - len(antes)}." in saida
    assert "Conversas: 200 de 200" in saida
    assert execucao()[0] == "concluida"
    linhas = consultar(CONVERSAS)
    depois = {tarefa: conteudo for tarefa, *conteudo in linhas}
    assert len(linhas) == len(depois) == 200
    assert consultar("SELECT count(*) FROM tarefa WHERE estado = 'concluida'") == [(200,)]
    assert antes.items() <= depois.items()

    assert feitas().keys() == depois.keys()
    assert vezes.items() <= feitas().items()


def test_morte_durante_a_chamada_debita_a_reserva(
    esperar, crivo, crivo_solto, banco_proprio, pasta, tmp_path, consultar, execucao, tarefas
):
    # Cada conversa custa o pior caso, 3,50. O teto cobre as cinco, sem folga.
    (tmp_path / "precos.yaml").write_text(
        "moeda: BRL\nmodelos:\n  pago: {entrada_por_milhao: 1.5, saida_por_milhao: 2}\n",
        encoding="utf-8",
    )
    (tmp_path / "travar").touch()
    custos = ("--precos", "precos.yaml", "--modelo", "pago", "--teto", "17,50")
    maximos = ("--max-entrada", 1_000_000, "--max-saida", 1_000_000)
    agente = ("--agente", "agente_teste:trava", "--concorrencia", 1)
    comando = crivo_solto("rodar", pasta, *agente, *custos, *maximos, url=banco_proprio)
    esperar(lambda: list(tmp_path.glob("travado-*")))
    comando.matar()
    assert execucao() == ("rodando", 7, Decimal("3.5"))
    (tmp_path / "travar").unlink()

    # A chamada cortada pode ter sido cobrada: o lugar dela no teto não é devolvido.
    retomar = ("retomar", id_mostrado(comando))
    pausada = crivo(*retomar, url=banco_proprio)
    assert pausada.returncode == 2
    assert "pausada por teto" in pausada.stderr
    assert execucao() == ("pausada_por_teto", Decimal("17.5"), 0)
    assert tarefas() == {"concluida": 4, "pendente": 1}
    orfas = consultar("SELECT debitado, custo FROM chamada WHERE estado = 'orfa'")
    assert orfas == [(Decimal("3.5"), None)]

    terminou_bem(crivo(*retomar, "--teto", 21, url=banco_proprio))
    assert execucao() == ("concluida", 21, 0)
    assert tarefas() == {"concluida": 5}
