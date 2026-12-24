"""A regra da comparação é gravada antes da primeira conversa e não muda depois."""

import threading

import pytest
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crivo.banco.conexao import config_alembic, criar_motor
from crivo.banco.modelos import Conversa, Execucao
from crivo.banco.repositorio import DadosLado, criar_execucao
from crivo.cenarios import Cenario
from crivo.contratos import RespostaAgente
from crivo.execucao import ConfigExecucao, LadoConfig, continuar, criar
from crivo.regra import RegraComparacao, de_json

TOTAL = 4


class Agente:
    """Agente dentro do próprio processo, que sempre responde "ok"."""

    def __init__(self, *_):
        pass

    def iniciar(self):
        pass

    matar = fechar = iniciar

    def abrir(self, conversa_id, semente):
        return self

    def responder(self, mensagem, historico):
        return RespostaAgente("ok")

    def encerrar(self):
        return {}


def cenarios() -> list[Cenario]:
    return [
        Cenario.model_validate(
            {
                "id": f"c{i}",
                "persona": {"nome": "Pessoa Fictícia", "descricao": "Direta."},
                "objetivo": "Receber uma resposta.",
                "limite_turnos": 3,
                "criterios": [{"id": "respondeu", "tipo": "texto", "contem": "ok"}],
                "roteiro": {
                    "abertura": ["oi"],
                    "respostas": [{"quando": ["ok"], "falas": ["valeu"], "encerra": "satisfeito"}],
                },
            }
        )
        for i in range(TOTAL)
    ]


@pytest.fixture
def motor_proprio(banco_proprio):
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


def nova(motor, lados="A", **extra):
    config = ConfigExecucao({lado: LadoConfig("m:f") for lado in lados}, **extra)
    return criar(motor, cenarios(), config, fabrica=Agente)


def ler(motor, execucao_id):
    """Regra gravada e quantas conversas já existem."""
    with Session(motor) as sessao:
        conversas = select(func.count()).where(Conversa.execucao_id == execucao_id)
        return sessao.get(Execucao, execucao_id).regra, sessao.scalar(conversas)


def interromper(motor, execucao_id):
    """Para depois da primeira conversa."""
    parar = threading.Event()
    resumo = continuar(
        motor,
        execucao_id,
        concorrencia=1,
        ao_concluir=lambda _: parar.set(),
        parar=parar,
        fabrica=Agente,
    )
    assert resumo.estado == "interrompida"
    assert 0 < resumo.concluidas < TOTAL


@pytest.mark.parametrize("lados", ["A", "AB"])
def test_criar_grava_a_regra_antes_da_primeira_conversa(motor_proprio, lados):
    regra, conversas = ler(motor_proprio, nova(motor_proprio, lados))
    assert (de_json(regra), conversas) == (RegraComparacao(), 0)
    assert regra["margem_pp"] == 10

    escolhida = RegraComparacao(margem_pp=15)
    regra, conversas = ler(motor_proprio, nova(motor_proprio, lados, regra=escolhida))
    assert (de_json(regra), conversas) == (escolhida, 0)


def test_interromper_e_retomar_nao_muda_a_regra(motor_proprio):
    execucao_id = nova(motor_proprio, regra=RegraComparacao(margem_pp=15))
    antes, _ = ler(motor_proprio, execucao_id)
    interromper(motor_proprio, execucao_id)
    assert ler(motor_proprio, execucao_id)[0] == antes
    with pytest.raises(TypeError, match="regra"):
        continuar(motor_proprio, execucao_id, regra=RegraComparacao(), fabrica=Agente)

    assert continuar(motor_proprio, execucao_id, fabrica=Agente).estado == "concluida"
    assert ler(motor_proprio, execucao_id) == (antes, TOTAL)
    with pytest.raises(IntegrityError, match="imutável"), Session(motor_proprio) as sessao:
        sessao.get(Execucao, execucao_id).regra = antes | {"margem_pp": 50}
        sessao.commit()
    assert ler(motor_proprio, execucao_id)[0] == antes


def test_execucao_antiga_continua_legivel_e_sem_regra(motor_proprio, crivo, banco_proprio):
    execucao_id = nova(motor_proprio)
    interromper(motor_proprio, execucao_id)
    # Só sem o gatilho a regra sai. Descer e subir deixa a execução como a que veio da 0003.
    with motor_proprio.begin() as conexao:
        conexao.execute(text("ALTER TABLE execucao DISABLE TRIGGER execucao_regra_imutavel"))
        conexao.execute(text("UPDATE execucao SET regra = NULL"))
    for comando, revisao in ((command.downgrade, "0003"), (command.upgrade, "head")):
        with motor_proprio.begin() as conexao:
            comando(config_alembic(conexao), revisao)
    assert ler(motor_proprio, execucao_id)[0] is None

    resumo = crivo("resumo", execucao_id, url=banco_proprio)
    assert resumo.returncode == 0, resumo.stderr
    assert str(execucao_id) in resumo.stdout

    final = continuar(motor_proprio, execucao_id, fabrica=Agente)
    assert (final.estado, final.concluidas) == ("concluida", TOTAL)
    assert ler(motor_proprio, execucao_id) == (None, TOTAL)


def test_sem_informar_a_regra_o_repositorio_grava_nulo(sessao):
    execucao = criar_execucao(sessao, lados={"A": DadosLado("m:f")}, rotulo=None, semente=1)
    consulta = text("SELECT regra IS NULL FROM execucao WHERE id = :id")
    assert sessao.scalar(consulta, {"id": execucao.id}) is True
