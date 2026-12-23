"""Mensagens e códigos de saída do comando real."""

from pathlib import Path

import pytest
from sqlalchemy import make_url, select
from sqlalchemy.orm import Session

from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import Conversa, Execucao

CENARIOS = Path(__file__).parents[2] / "cenarios" / "lanchonete"
SIMPLES = CENARIOS / "pedido-simples.yaml"
TOTAL = len(list(CENARIOS.glob("*.yaml")))


def erro_claro(processo) -> str:
    assert processo.returncode == 2, processo.stdout + processo.stderr
    assert "Traceback" not in processo.stderr
    return processo.stderr


def execucoes(url: str) -> list[Execucao]:
    motor = criar_motor(url)
    try:
        with Session(motor) as sessao:
            return list(sessao.scalars(select(Execucao)))
    finally:
        motor.dispose()


def test_validar_nao_precisa_de_banco(crivo):
    processo = crivo("validar", CENARIOS)
    assert processo.returncode == 0, processo.stderr
    assert "pedido-simples: válido" in processo.stdout
    assert processo.stdout.splitlines()[-1] == f"Cenários válidos: {TOTAL}"


def test_ajuda_redirecionada_mantem_acentos(crivo):
    assert "Confere os cenários" in crivo("--help").stdout


@pytest.mark.parametrize("comando", ["validar", "rodar"])
def test_yaml_invalido_aponta_o_campo_e_nao_cria_execucao(crivo, banco_proprio, tmp_path, comando):
    pasta = tmp_path / "cenarios"
    pasta.mkdir()
    (pasta / "a.yaml").write_bytes(SIMPLES.read_bytes())
    ruim = SIMPLES.read_text(encoding="utf-8").replace("limite_turnos: 10", "limite_turnos: dez")
    (pasta / "b.yaml").write_text(ruim, encoding="utf-8")
    mensagem = erro_claro(crivo(comando, pasta, url=banco_proprio))
    assert "b.yaml" in mensagem
    assert "limite_turnos: deve ser um número inteiro" in mensagem
    assert execucoes(banco_proprio) == []


def test_agente_local_com_erro_em_um_cenario_nao_para_os_demais(crivo, banco_proprio, tmp_path):
    (tmp_path / "meu_agente.py").write_text(
        "from crivo.demo.lanchonete import responder as original\n"
        "def responder(mensagem, contexto):\n"
        "    if 'bacon' in mensagem:\n"
        "        raise RuntimeError('quebrou\\x1b[2J\\nPASSOU falso')\n"
        "    contexto.estado['media'] = float('nan')\n"
        "    return original(mensagem, contexto)\n",
        encoding="utf-8",
    )
    processo = crivo("rodar", CENARIOS, "--agente", "meu_agente:responder", url=banco_proprio)
    assert processo.returncode == 0, processo.stderr
    assert "muda-de-ideia (versão 1), encerramento: erro_agente" in processo.stdout
    assert "FALHOU itens-certos" in processo.stdout
    assert "pedido-simples (versão 1), encerramento: satisfeito" in processo.stdout
    # A mensagem do agente não controla o terminal nem forja uma linha.
    assert "\x1b" not in processo.stdout
    assert "\nPASSOU falso" not in processo.stdout

    motor = criar_motor(banco_proprio)
    with Session(motor) as sessao:
        assert sessao.scalars(select(Execucao.estado)).all() == ["concluida"]
        conversas = {c.cenario_versao.cenario_id: c for c in sessao.scalars(select(Conversa))}
        assert len(conversas) == TOTAL
        estado = conversas["pedido-simples"].estado_final
        assert estado["media"] == {"$numero_nao_finito": "NaN"}
    motor.dispose()


@pytest.mark.parametrize(
    ("argumentos", "trecho"),
    [
        (["--agente", "nao_existe:f"], "Módulo do agente não encontrado"),
        (["--agente", "sai:f"], "SystemExit"),
        (["--agente", "sem_funcao"], "pacote.modulo:funcao"),
        (["--semente", str(2**63)], "semente"),
        (["--semente", "abc"], "número inteiro"),
    ],
)
def test_argumento_errado_nao_cria_execucao(crivo, banco_url, tmp_path, argumentos, trecho):
    (tmp_path / "sai.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    antes = len(execucoes(banco_url))
    assert trecho in erro_claro(crivo("rodar", CENARIOS, *argumentos, url=banco_url))
    assert len(execucoes(banco_url)) == antes


def test_banco_sem_configuracao_ou_fora_do_ar(crivo):
    assert ".env.example" in erro_claro(crivo("rodar", CENARIOS))
    url = "postgresql+psycopg://crivo:senha-secreta@127.0.0.1:1/crivo"
    for comando in (["rodar", CENARIOS], ["banco", "migrar"]):
        mensagem = erro_claro(crivo(*comando, url=url))
        assert "docker compose up" in mensagem
        assert "senha-secreta" not in mensagem


def test_banco_novo_pede_migracao_e_depois_funciona(crivo, motor_vazio):
    url = make_url(motor_vazio.url).render_as_string(hide_password=False)
    assert "crivo banco migrar" in erro_claro(crivo("rodar", SIMPLES, url=url))
    for _ in range(2):
        processo = crivo("banco", "migrar", url=url)
        assert processo.returncode == 0, processo.stderr
    assert crivo("rodar", SIMPLES, url=url).returncode == 0
