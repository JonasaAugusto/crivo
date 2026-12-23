"""Motor paralelo pela API interna, com threads, processos e PostgreSQL de verdade."""

import threading
import time
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import CenarioVersao, Conversa, Execucao, Tarefa
from crivo.banco.repositorio import mudar_estado
from crivo.cenarios import Cenario
from crivo.contratos import RespostaAgente
from crivo.execucao import ConfigExecucao, ErroExecucao, LadoConfig, continuar, criar
from crivo.isolamento import AgenteIsolado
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
    """Agente dentro do próprio processo, só para o que não depende do isolamento.

    `acao` recebe a mensagem e o agente, e devolve a resposta.
    """

    def __init__(self, acao=None):
        self.acao = acao or (lambda mensagem, agente: "ok")
        self.morto = threading.Event()
        self.fechado = False

    def iniciar(self):
        pass

    def matar(self):
        self.morto.set()

    def fechar(self):
        self.fechado = True

    def abrir(self, conversa_id, semente):
        return self

    def responder(self, mensagem, historico):
        resposta = self.acao(mensagem, self)
        return RespostaAgente(resposta) if isinstance(resposta, str) else resposta

    def encerrar(self):
        return {}

    def travar(self):
        """Só termina com `matar`, como um processo encerrado no meio da resposta."""
        assert self.morto.wait(20)
        raise RuntimeError("cortado")


def usar(acao=None):
    return lambda *_: Agente(acao)


def nova(motor, quantos=4, *, lados="A", lado=None, **extra) -> uuid.UUID:
    config = ConfigExecucao({x: lado or LadoConfig("m:f") for x in lados}, **extra)
    return criar(motor, cenarios(quantos), config, fabrica=usar())


def gravadas(motor, execucao_id) -> list[tuple]:
    """Tudo o que deve se repetir em cada conversa, na ordem da fila."""
    with Session(motor) as sessao:
        consulta = select(Conversa).where(Conversa.execucao_id == execucao_id)
        return [
            (
                c.ordem,
                c.cenario_versao_id,
                c.semente,
                c.encerramento,
                c.erro,
                [(x.papel, x.texto, x.chamadas) for x in c.turnos],
                [(x.criterio_id, x.resultado, x.evidencia) for x in c.vereditos],
            )
            for c in sessao.scalars(consulta.order_by(Conversa.ordem))
        ]


def contar(motor, tabela) -> int:
    with Session(motor) as sessao:
        return sessao.scalar(select(func.count()).select_from(tabela))


def test_criar_grava_lados_precos_e_a_fila_sem_conversar(motor_proprio):
    agentes = []

    def fabrica(referencia, tempo_turno):
        agentes.append((referencia, tempo_turno, Agente()))
        return agentes[-1][2]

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
    assert sorted((referencia, tempo, a.fechado) for referencia, tempo, a in agentes) == [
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


def test_8_threads_dao_o_mesmo_conteudo_em_menos_da_metade_do_tempo(motor_proprio):
    def demorar(mensagem, agente):
        time.sleep(0.05)
        return "ok"

    def medir(concorrencia):
        execucao_id = nova(motor_proprio, 40)
        avisos = []
        inicio = time.monotonic()
        resumo = continuar(
            motor_proprio,
            execucao_id,
            concorrencia=concorrencia,
            ao_concluir=lambda c: avisos.append((threading.get_ident(), c.resultado.cenario_id)),
            fabrica=usar(demorar),
        )
        duracao = time.monotonic() - inicio
        assert (resumo.estado, resumo.motivo) == ("concluida", None)
        assert (resumo.total, resumo.concluidas) == (40, 40)
        assert (resumo.criterios_passaram, resumo.criterios_falharam) == (80, 0)
        # Todos os avisos chegam, e só na thread de quem chamou.
        assert {thread for thread, _ in avisos} == {threading.get_ident()}
        assert sorted(id_ for _, id_ in avisos) == [f"c{i:03}" for i in range(40)]
        return duracao, gravadas(motor_proprio, execucao_id)

    tempo_de_uma, conteudo = medir(1)
    tempo_de_oito, em_paralelo = medir(8)
    assert tempo_de_oito < tempo_de_uma / 2
    assert len(conteudo) == 40
    assert em_paralelo == conteudo


@pytest.mark.parametrize("concorrencia", [0, 17])
def test_concorrencia_fora_da_faixa(motor, concorrencia):
    with pytest.raises(ErroExecucao, match="concorrência precisa ficar entre 1 e 16"):
        continuar(motor, uuid.uuid4(), concorrencia=concorrencia)


def test_aviso_traz_versao_lado_e_repeticao(motor_proprio):
    execucao_id = nova(motor_proprio, 1, lados="AB", repeticoes=2)
    avisos = []
    continuar(motor_proprio, execucao_id, ao_concluir=avisos.append, fabrica=usar())
    assert sorted((a.versao, a.lado, a.repeticao) for a in avisos) == [
        (1, "A", 1),
        (1, "A", 2),
        (1, "B", 1),
        (1, "B", 2),
    ]


def test_usa_o_cenario_gravado_e_nao_o_atual(motor_proprio):
    config = ConfigExecucao({"A": LadoConfig("m:f")})
    antiga = criar(motor_proprio, [cenario("c", "fala antiga")], config, fabrica=usar())
    criar(motor_proprio, [cenario("c", "fala nova")], config, fabrica=usar())
    continuar(motor_proprio, antiga, fabrica=usar())
    turnos = gravadas(motor_proprio, antiga)[0][5]
    assert turnos[0] == ("cliente", "fala antiga", [])


@pytest.fixture
def isolados(tmp_path, monkeypatch):
    """Escreve o agente e devolve a fábrica e os processos que ela criou."""
    (tmp_path / "agente_do_motor.py").write_text(
        "import time\n"
        "def responder(mensagem, contexto):\n"
        "    if mensagem == 'trava':\n"
        "        time.sleep(60)\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    processos = []

    class Espiao(AgenteIsolado):
        def iniciar(self):
            super().iniciar()
            processos.append(self._processo._arvore.processo)

    return LadoConfig("agente_do_motor:responder"), processos, lambda r, t: Espiao(r, tempo_turno=t)


def test_agente_que_trava_ocupa_so_a_propria_thread(motor_proprio, isolados):
    lado, processos, fabrica = isolados
    conjunto = [cenario("a-trava", "trava"), *cenarios(8)]
    execucao_id = criar(motor_proprio, conjunto, ConfigExecucao({"A": lado}, tempo_turno=1))
    ordem = []
    resumo = continuar(
        motor_proprio,
        execucao_id,
        concorrencia=2,
        ao_concluir=lambda c: ordem.append(c.resultado.cenario_id),
        fabrica=fabrica,
    )
    assert (resumo.estado, resumo.concluidas) == ("concluida", 9)
    conversas = gravadas(motor_proprio, execucao_id)
    assert (conversas[0][3], conversas[0][4]) == (
        "erro_agente",
        "TempoEsgotado: o agente não respondeu em 1 s",
    )
    assert {c[3] for c in conversas[1:]} == {"satisfeito"}
    assert ordem.index("a-trava") > 0  # a outra thread seguiu trabalhando
    assert processos
    assert all(processo.poll() is not None for processo in processos)


def test_recusa_continuar_o_que_acabou_ou_nao_existe(motor_proprio):
    inexistente = uuid.uuid4()
    with pytest.raises(ErroExecucao, match=f"{inexistente} não existe"):
        continuar(motor_proprio, inexistente, fabrica=usar())

    concluida = nova(motor_proprio, 1)
    continuar(motor_proprio, concluida, fabrica=usar())
    with pytest.raises(ErroExecucao, match="já está concluída"):
        continuar(motor_proprio, concluida, fabrica=usar())

    falhou = nova(motor_proprio, 1)
    with Session(motor_proprio) as sessao, sessao.begin():
        mudar_estado(sessao, falhou, "falhou", "da fase 1")
    with pytest.raises(ErroExecucao, match="não pode ser retomada"):
        continuar(motor_proprio, falhou, fabrica=usar())
    with Session(motor_proprio) as sessao:
        assert sessao.get(Execucao, falhou).motivo == "da fase 1"


def test_continua_a_execucao_de_um_processo_morto(motor_proprio):
    """Tarefas e estado ficaram como `rodando`, sem ninguém com a trava."""
    execucao_id = nova(motor_proprio, 4)
    with Session(motor_proprio) as sessao, sessao.begin():
        sessao.execute(update(Tarefa).where(Tarefa.ordem < 2).values(estado="rodando", tentativa=1))
    assert continuar(motor_proprio, execucao_id, fabrica=usar()).estado == "concluida"
    with Session(motor_proprio) as sessao:
        consulta = select(Conversa.ordem, Conversa.tentativa).order_by(Conversa.ordem)
        assert [tuple(x) for x in sessao.execute(consulta)] == [(0, 2), (1, 2), (2, 1), (3, 1)]
