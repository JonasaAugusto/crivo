"""O código novo com um banco ainda na 0004: a leitura do cliente simulado não pode parar."""

import pytest
from alembic import command
from alembic.migration import MigrationContext
from sqlalchemy import make_url
from sqlalchemy.orm import Session

from crivo.banco.conexao import config_alembic
from crivo.banco.modelos import Conversa, Tarefa, Turno
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import Cenario


def revisao(motor):
    with motor.connect() as conexao:
        return MigrationContext.configure(conexao).get_current_revision()


@pytest.fixture
def lida(motor_vazio):
    """Execução por LLM com uma conversa, em um banco na 0004."""
    with motor_vazio.begin() as conexao:
        command.upgrade(config_alembic(conexao), "0004")
    cenario = Cenario.model_validate(
        {
            "id": "a",
            "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
            "objetivo": "Pedir.",
            "limite_turnos": 3,
            "criterios": [{"id": "c", "tipo": "texto", "nao_contem": "grátis"}],
        }
    )
    with Session(motor_vazio) as sessao, sessao.begin():
        versao = registrar_versao(sessao, cenario).id
        execucao = criar_execucao(sessao, lados={"A": DadosLado("m:a")}, rotulo=None, semente=1)
        execucao.modo, execucao.simulador, execucao.estado = "llm", {}, "concluida"
        comum = {
            "execucao_id": execucao.id,
            "cenario_versao_id": versao,
            "ordem": 0,
            "semente": 1,
            "tentativa": 1,
        }
        tarefa = Tarefa(lado="A", repeticao=1, estado="concluida", **comum)
        sessao.add(tarefa)
        sessao.flush()
        conversa = Conversa(
            tarefa_id=tarefa.id,
            encerramento="satisfeito",
            simulador_invalido=[],
            turnos=[Turno(ordem=0, papel="cliente", texto="Oi", chamadas=[])],
            **comum,
        )
        sessao.add(conversa)
        sessao.flush()
        return execucao.id, conversa.id


def test_gravar_leitura_e_resumo_funcionam_na_0004(crivo, motor_vazio, lida, tmp_path):
    execucao, conversa = lida
    url = make_url(motor_vazio.url).render_as_string(hide_password=False)
    (tmp_path / "r.yaml").write_text(
        f"execucao: {execucao}\nconversas:\n"
        f"  - {{numero: 1, id: {conversa}, simulador_invalido: false}}\n",
        encoding="utf-8",
    )
    gravada = crivo("leitura", "gravar", "r.yaml", url=url)
    assert gravada.returncode == 0, gravada.stderr
    resumo = crivo("resumo", execucao, url=url)
    assert resumo.returncode == 0, resumo.stderr
    assert "leitura do autor: 0 de 1" in resumo.stdout
    assert revisao(motor_vazio) == "0004"  # nenhum comando migra por conta própria


def test_os_outros_comandos_pedem_a_migracao(crivo, motor_vazio, lida):
    url = make_url(motor_vazio.url).render_as_string(hide_password=False)
    for comando in (["comparar", lida[0]], ["leitura", "preparar", lida[0]], ["painel"]):
        processo = crivo(*comando, url=url)
        assert processo.returncode != 0
        assert "crivo banco migrar" in processo.stderr
        assert "Traceback" not in processo.stderr
