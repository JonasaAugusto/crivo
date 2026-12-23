"""Motor paralelo pela API interna, com threads, processos e PostgreSQL de verdade."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import CenarioVersao, Execucao, Tarefa
from crivo.cenarios import Cenario
from crivo.execucao import ConfigExecucao, ErroExecucao, LadoConfig, criar
from crivo.precos import ErroPrecos, Preco, TabelaPrecos

D = Decimal
LANCHONETE = "crivo.demo.lanchonete:responder"
PRECOS = TabelaPrecos("BRL", {"pago": Preco(D("1.5"), D(2)), "livre": Preco(D(0), D(0))})
# Um milhão de tokens de entrada a 1,50, e um de saída a 2: pior caso de 3,50 por chamada.
PAGO = {"modelo": "pago", "max_entrada": 1_000_000, "max_saida": 1_000_000}


@pytest.fixture
def motor_proprio(banco_proprio):
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


def cenario(id_: str, abertura: str = "oi", **campos) -> Cenario:
    """O cliente fala uma vez e se dá por satisfeito com a primeira resposta."""
    return Cenario.model_validate(
        {
            "id": id_,
            "persona": {"nome": "Pessoa Fictícia", "descricao": "Direta."},
            "objetivo": "Receber uma resposta.",
            "limite_turnos": 3,
            "criterios": [
                {"id": "respondeu", "tipo": "texto", "contem": "ok"},
                {"id": "sem-frete", "tipo": "texto", "nao_contem": "frete"},
            ],
            "roteiro": {
                "abertura": [abertura],
                "respostas": [{"quando": ["ok"], "falas": ["valeu"], "encerra": "satisfeito"}],
            },
        }
        | campos
    )


def cenarios(quantos: int) -> list[Cenario]:
    return [cenario(f"c{i:03}") for i in range(quantos)]


class Agente:
    """Agente dentro do próprio processo, só para o que não depende do isolamento."""

    def __init__(self, referencia="m:f", tempo_turno=60):
        self.referencia, self.tempo_turno = referencia, tempo_turno
        self.fechado = False

    def iniciar(self):
        pass

    def matar(self):
        pass

    def fechar(self):
        self.fechado = True


def contar(motor, tabela) -> int:
    with Session(motor) as sessao:
        return sessao.scalar(select(func.count()).select_from(tabela))


def test_criar_grava_lados_precos_e_a_fila_sem_conversar(motor_proprio):
    agentes = []

    def fabrica(*argumentos):
        agentes.append(Agente(*argumentos))
        return agentes[-1]

    config = ConfigExecucao(
        lados={"B": LadoConfig("m:b", "livre"), "A": LadoConfig("m:a", **PAGO)},
        rotulo="r",
        semente=7,
        repeticoes=3,
        tempo_turno=9,
        teto=D("10.5"),
        precos=PRECOS,
    )
    execucao_id = criar(motor_proprio, cenarios(2)[::-1], config, fabrica=fabrica)
    assert isinstance(execucao_id, uuid.UUID)
    assert sorted((a.referencia, a.tempo_turno, a.fechado) for a in agentes) == [
        ("m:a", 9, True),
        ("m:b", 9, True),
    ]
    with Session(motor_proprio) as sessao:
        execucao = sessao.get(Execucao, execucao_id)
        assert (execucao.rotulo, execucao.semente, execucao.repeticoes) == ("r", 7, 3)
        assert (execucao.tempo_turno_s, execucao.teto, execucao.moeda) == (9, D("10.5"), "BRL")
        assert TabelaPrecos.de_json(execucao.precos) == PRECOS
        assert [
            (x.lado, x.agente, x.modelo, x.max_entrada, x.max_saida) for x in execucao.lados
        ] == [
            ("A", "m:a", "pago", 1_000_000, 1_000_000),
            ("B", "m:b", "livre", None, None),
        ]
        tarefas = sessao.scalars(select(Tarefa).order_by(Tarefa.ordem)).all()
        assert len(tarefas) == 2 * 2 * 3
        assert {(t.estado, t.tentativa) for t in tarefas} == {("pendente", 0)}
        nomes = [sessao.get(CenarioVersao, t.cenario_versao_id).cenario_id for t in tarefas]
        assert nomes == ["c000", "c000", "c001", "c001"] * 3


@pytest.mark.parametrize(
    ("mudanca", "erro", "trecho"),
    [
        ({"lados": {"A": LadoConfig("nao_existe:f")}}, ErroConfiguracaoAgente, "não encontrado"),
        (
            {"lados": {"A": LadoConfig(LANCHONETE), "B": LadoConfig("nao_existe:f")}},
            ErroConfiguracaoAgente,
            "não encontrado",
        ),
        ({"lados": {"A": LadoConfig(LANCHONETE, "caro")}}, ErroPrecos, "caro não tem preço"),
        (
            {"lados": {"A": LadoConfig(LANCHONETE, "livre"), "B": LadoConfig(LANCHONETE, "x")}},
            ErroPrecos,
            "x não tem preço",
        ),
        ({"lados": {"A": LadoConfig(LANCHONETE, **PAGO)}}, ErroPrecos, "o teto de custo"),
        ({"teto": D(1)}, ErroPrecos, "exige declarar o modelo"),
        ({"lados": {"B": LadoConfig(LANCHONETE)}}, ErroExecucao, "lado A"),
        ({"repeticoes": 0}, ErroExecucao, "repetições precisa ficar entre 1 e 50"),
        ({"repeticoes": 51}, ErroExecucao, "repetições"),
        ({"tempo_turno": 0}, ErroExecucao, "tempo limite"),
        ({"semente": 2**63}, ErroExecucao, "semente"),
    ],
)
def test_criar_recusa_sem_gravar_nada(motor, mudanca, erro, trecho):
    antes = contar(motor, Execucao), contar(motor, CenarioVersao)
    config = ConfigExecucao(**{"lados": {"A": LadoConfig(LANCHONETE)}, "precos": PRECOS} | mudanca)
    with pytest.raises(erro, match=trecho):
        criar(motor, cenarios(1), config)
    assert (contar(motor, Execucao), contar(motor, CenarioVersao)) == antes


def test_criar_recusa_conjunto_vazio_ou_sem_roteiro(motor):
    config = ConfigExecucao({"A": LadoConfig(LANCHONETE)})
    antes = contar(motor, Execucao)
    with pytest.raises(ErroExecucao, match="Nenhum cenário"):
        criar(motor, [], config)
    with pytest.raises(ErroExecucao, match="roteiro.*sem-roteiro"):
        criar(motor, [cenario("a"), cenario("sem-roteiro", roteiro=None)], config)
    assert contar(motor, Execucao) == antes
