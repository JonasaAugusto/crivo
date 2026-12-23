"""A chave de API não pode chegar ao banco, nem quando o agente a devolve na resposta."""

import threading
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from crivo.agentes_remotos import criar_agente_remoto
from crivo.avaliadores import avaliar
from crivo.banco.conexao import criar_motor
from crivo.banco.fila import concluir_tarefa, criar_tarefas, planejar_tarefas, retirar_tarefa
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import carregar_conjunto
from crivo.config_remota import ConfigHttp, ConfigOpenAI, ConfigSimulador, descrever, para_json
from crivo.contratos import FalaCliente
from crivo.conversa import conversar
from crivo.llm import ParametrosLLM
from crivo.medidor import MedidorBanco
from crivo.precos import PERFIL_ROTEIRO, PerfilChamada
from crivo.rede import Politica

LANCHONETE = Path(__file__).parents[2] / "cenarios" / "lanchonete"
CHAVE = "sk-ficticia-0123456789"
VARIAVEL = "CRIVO_CHAVE_TESTE"
PARAMETROS = ParametrosLLM("modelo-local", 3000, 300)
ECO = {
    "chamadas": [{"nome": CHAVE, "argumentos": {CHAVE: CHAVE}}],
    "estado": {"autorizacao": f"Bearer {CHAVE}"},
}


@pytest.fixture
def motor_proprio(banco_proprio):
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


class Cliente:
    def falar(self, historico):
        return FalaCliente("Oi", "satisfeito" if len(historico) >= 4 else "continua")


def tudo_que_esta_gravado(motor) -> str:
    with motor.connect() as conexao:
        return "\n".join(
            linha
            for tabela in inspect(motor).get_table_names()
            for linha in conexao.scalars(text(f'SELECT t::text FROM "{tabela}" t'))  # noqa: S608
        )


@pytest.mark.parametrize("tipo", ["http", "openai"])
def test_chave_nao_e_gravada(motor_proprio, servidor_http, monkeypatch, tipo):
    monkeypatch.setenv(VARIAVEL, CHAVE)
    respostas = iter([200, 500])  # o primeiro turno grava a resposta; o segundo, o erro

    def atender(conexao):
        conexao.ler_pedido()
        uso = {"modelo": CHAVE, "tokens_entrada": 50, "tokens_saida": 1}
        chat = {
            "model": CHAVE,
            "choices": [{"message": {"content": CHAVE}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 1},
            "crivo": ECO,
        }
        corpo = chat if tipo == "openai" else {"texto": CHAVE, "uso": uso} | ECO
        conexao.responder(corpo, status=next(respostas), cabecalhos={"X-Eco": CHAVE})

    servidor = servidor_http(atender)
    config = (
        ConfigOpenAI(servidor.url, PARAMETROS, chave_env=VARIAVEL)
        if tipo == "openai"
        else ConfigHttp(servidor.url, VARIAVEL)
    )
    simulador = ConfigSimulador(servidor.url, PARAMETROS, chave_env=VARIAVEL)
    cenario = carregar_conjunto(LANCHONETE)[0]
    with Session(motor_proprio) as sessao, sessao.begin():
        versao = registrar_versao(sessao, cenario)
        execucao = criar_execucao(
            sessao,
            lados={"A": DadosLado(descrever(config), config=para_json(config))},
            rotulo=None,
            semente=1,
            modo="llm",
            simulador=para_json(simulador),
        )
        planejadas = planejar_tarefas(
            [(cenario.id, versao.id)], semente=1, lados=("A",), repeticoes=1
        )
        criar_tarefas(sessao, execucao.id, planejadas)
        tarefa = retirar_tarefa(sessao, execucao.id)

    perfis = {"agente": PerfilChamada(), "simulador": PERFIL_ROTEIRO}
    resultado = conversar(
        cenario,
        criar_agente_remoto(config, politica=Politica(), tempo_turno=5),
        Cliente(),
        conversa_id="c",
        semente=1,
        medidor=MedidorBanco(motor_proprio, tarefa, perfis, None, threading.Event()),
    )
    assert resultado.encerramento == "erro_agente"
    with Session(motor_proprio) as sessao, sessao.begin():
        concluir_tarefa(sessao, tarefa, resultado, avaliar(cenario, resultado))

    gravado = tudo_que_esta_gravado(motor_proprio)
    # A busca enxerga os quatro lugares: configurações, resposta, estado e erro.
    assert gravado.count(VARIAVEL) == 2
    assert gravado.count("[CHAVE]") >= 5
    assert "código 500" in gravado
    assert CHAVE not in gravado
