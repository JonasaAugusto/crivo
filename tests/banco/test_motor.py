"""Motor paralelo pela API interna, com threads, processos e PostgreSQL de verdade."""

import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import CenarioVersao, Chamada, Conversa, Execucao, Tarefa
from crivo.banco.repositorio import mudar_estado
from crivo.cenarios import Cenario
from crivo.contratos import RespostaAgente, Uso
from crivo.execucao import (
    ConfigExecucao,
    ErroExecucao,
    LadoConfig,
    ResumoExecucao,
    continuar,
    criar,
)
from crivo.isolamento import AgenteIsolado
from crivo.precos import ErroPrecos, Preco, TabelaPrecos
from crivo.usuario_simulado import UsuarioRoteirizado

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


LADO_PAGO = LadoConfig("m:f", **PAGO)


def cobrar(entrada=1_000_000, saida=1_000_000):
    """Ação que informa o uso; com os valores padrão, custa 3,50."""
    return lambda mensagem, agente: RespostaAgente("ok", uso=Uso("pago", entrada, saida))


def fiscalizar_teto(motor) -> None:
    # Conferida pelo PostgreSQL em cada gravação: vale para todos os instantes.
    with motor.begin() as conexao:
        conexao.execute(
            text("ALTER TABLE execucao ADD CONSTRAINT teto CHECK (gasto + reservado <= teto)")
        )


def saldo(motor, execucao_id) -> tuple[Decimal, Decimal]:
    """Gasto e reservado, com o gasto conferido contra as chamadas."""
    with Session(motor) as sessao:
        execucao = sessao.get(Execucao, execucao_id)
        consulta = select(func.coalesce(func.sum(Chamada.debitado), 0))
        assert sessao.scalar(consulta.where(Chamada.execucao_id == execucao_id)) == execucao.gasto
        return execucao.gasto, execucao.reservado


def pares_incompletos(motor, execucao_id) -> int:
    """Pares com alguma conversa iniciada e sem as duas concluídas."""
    with Session(motor) as sessao:
        pares = (
            select(Tarefa.cenario_versao_id)
            .where(Tarefa.execucao_id == execucao_id)
            .group_by(Tarefa.cenario_versao_id, Tarefa.repeticao)
            .having(func.sum(Tarefa.tentativa) > 0)
            .having(func.count().filter(Tarefa.estado == "concluida") < 2)
        )
        return sessao.scalar(select(func.count()).select_from(pares.subquery()))


def conferir_parada(motor, execucao_id) -> None:
    """Nada ficou no meio: nem tarefa com dono, nem dinheiro reservado."""
    with Session(motor) as sessao:
        estados = sessao.scalars(
            select(Tarefa.estado).where(Tarefa.execucao_id == execucao_id).distinct()
        ).all()
    assert "rodando" not in estados
    assert saldo(motor, execucao_id)[1] == 0


def conferir_completa(motor, execucao_id, total) -> None:
    conferir_parada(motor, execucao_id)
    with Session(motor) as sessao:
        assert sessao.get(Execucao, execucao_id).estado == "concluida"
        consulta = select(func.count(), func.count(Conversa.tarefa_id.distinct()))
        linha = sessao.execute(consulta.where(Conversa.execucao_id == execucao_id)).one()
    assert tuple(linha) == (total, total)


def test_16_threads_pausam_no_teto_e_um_teto_maior_termina(motor_proprio):
    fiscalizar_teto(motor_proprio)
    # Cabem 10 chamadas de 3,50; as 40 conversas, em 20 pares, precisam de 140.
    execucao_id = nova(motor_proprio, 20, lados="AB", lado=LADO_PAGO, teto=D("35.5"), precos=PRECOS)
    pausada = continuar(motor_proprio, execucao_id, concorrencia=16, fabrica=usar(cobrar()))
    assert (pausada.estado, pausada.concluidas, pausada.total) == ("pausada_por_teto", 10, 40)
    assert "passa do teto" in pausada.motivo
    conferir_parada(motor_proprio, execucao_id)
    assert saldo(motor_proprio, execucao_id) == (D(35), 0)
    assert pares_incompletos(motor_proprio, execucao_id) <= 16

    # Sem aumentar o teto, pausa de novo e não gasta nada.
    outra = continuar(motor_proprio, execucao_id, concorrencia=16, fabrica=usar(cobrar()))
    assert (outra.estado, outra.concluidas) == ("pausada_por_teto", 10)
    assert saldo(motor_proprio, execucao_id) == (D(35), 0)
    with pytest.raises(ErroExecucao, match="maior que o gasto atual, de 35.0+ BRL"):
        continuar(motor_proprio, execucao_id, teto=D(35), fabrica=usar(cobrar()))
    with Session(motor_proprio) as sessao:
        assert sessao.get(Execucao, execucao_id).estado == "pausada_por_teto"

    final = continuar(
        motor_proprio, execucao_id, concorrencia=16, teto=D(140), fabrica=usar(cobrar())
    )
    assert (final.estado, final.motivo, final.concluidas) == ("concluida", None, 40)
    conferir_completa(motor_proprio, execucao_id, 40)
    assert saldo(motor_proprio, execucao_id) == (D(140), 0)


def test_pausa_deixa_terminar_a_conversa_em_andamento(motor_proprio):
    """O lado B é caro demais e é negado enquanto o A ainda responde."""
    negada = threading.Event()

    def responder(mensagem, agente):
        assert negada.wait(20)
        return cobrar()(mensagem, agente)

    class Caro(Agente):
        def fechar(self):  # a thread fecha o agente ao sair, depois da negativa
            negada.set()

    config = ConfigExecucao(
        {"A": LADO_PAGO, "B": LadoConfig("m:caro", "pago", 2_000_000, 1_000_000)},
        teto=D(4),
        precos=PRECOS,
    )
    execucao_id = criar(motor_proprio, cenarios(5), config, fabrica=usar())
    resumo = continuar(
        motor_proprio,
        execucao_id,
        concorrencia=2,
        fabrica=lambda referencia, _: Caro() if referencia == "m:caro" else Agente(responder),
    )
    assert (resumo.estado, resumo.concluidas) == ("pausada_por_teto", 1)
    assert gravadas(motor_proprio, execucao_id)[0][3] == "satisfeito"
    assert saldo(motor_proprio, execucao_id) == (D("3.5"), 0)
    conferir_parada(motor_proprio, execucao_id)


def parar_apos(motor, execucao_id, concluidas, concorrencia) -> ResumoExecucao:
    """Aciona `parar` depois de tantas conclusões."""
    parar, contagem = threading.Event(), []

    def contar_conclusao(conversa):
        contagem.append(conversa)
        if len(contagem) == concluidas:
            parar.set()

    return continuar(
        motor,
        execucao_id,
        concorrencia=concorrencia,
        ao_concluir=contar_conclusao,
        parar=parar,
        fabrica=usar(),
    )


@pytest.mark.parametrize("concorrencia", [1, 4, 16])
def test_parada_deixa_no_maximo_um_par_incompleto_por_thread(motor_proprio, concorrencia):
    execucao_id = nova(motor_proprio, 30, lados="AB", repeticoes=2)
    paradas = 0
    # Várias paradas seguidas na mesma execução: o limite também vale depois de retomar.
    for ponto in (1, 2, 7, 12, 5):
        resumo = parar_apos(motor_proprio, execucao_id, ponto, concorrencia)
        assert (resumo.estado, resumo.motivo) == ("interrompida", "Interrompida pelo usuário.")
        assert pares_incompletos(motor_proprio, execucao_id) <= concorrencia
        conferir_parada(motor_proprio, execucao_id)
        paradas += 1
    assert paradas == 5
    antes = gravadas(motor_proprio, execucao_id)
    assert continuar(motor_proprio, execucao_id, fabrica=usar()).concluidas == 120
    conferir_completa(motor_proprio, execucao_id, 120)
    depois = {conversa[0]: conversa for conversa in gravadas(motor_proprio, execucao_id)}
    assert all(depois[conversa[0]] == conversa for conversa in antes)


def test_parar_corta_agentes_bloqueados(motor_proprio, isolados):
    lado, processos, fabrica = isolados
    conjunto = [cenario(f"trava-{i}", "trava") for i in range(6)]
    execucao_id = criar(motor_proprio, conjunto, ConfigExecucao({"A": lado}))
    parar, acionado = threading.Event(), []

    def acionar():
        limite = time.monotonic() + 30
        while len(set(processos)) < 4 and time.monotonic() < limite:
            time.sleep(0.05)
        time.sleep(0.5)  # os agentes já estão no meio da resposta
        acionado.append(time.monotonic())
        parar.set()

    thread = threading.Thread(target=acionar)
    thread.start()
    resumo = continuar(motor_proprio, execucao_id, parar=parar, fabrica=fabrica)
    assert time.monotonic() - acionado[0] < 5
    thread.join()
    assert (resumo.estado, resumo.concluidas) == ("interrompida", 0)
    assert len(set(processos)) == 4  # `abrir` também passa por `iniciar`
    assert all(processo.poll() is not None for processo in processos)
    assert gravadas(motor_proprio, execucao_id) == []  # nenhum erro_agente falso
    conferir_parada(motor_proprio, execucao_id)
    assert continuar(motor_proprio, execucao_id, fabrica=usar()).estado == "concluida"
    conferir_completa(motor_proprio, execucao_id, 6)


def test_parar_ja_acionado_nao_comeca_nenhuma(motor_proprio):
    execucao_id = nova(motor_proprio, 2)
    parar = threading.Event()
    parar.set()
    resumo = continuar(motor_proprio, execucao_id, parar=parar, fabrica=usar())
    assert (resumo.estado, resumo.motivo) == ("interrompida", "Interrompida pelo usuário.")
    with Session(motor_proprio) as sessao:
        assert sessao.scalar(select(func.sum(Tarefa.tentativa))) == 0


def test_custo_acima_do_maximo_declarado_interrompe(motor_proprio):
    execucao_id = nova(motor_proprio, 6, lado=LADO_PAGO, teto=D(100), precos=PRECOS)
    acima = cobrar(entrada=2_000_000)  # custa 5,00, e o declarado era 3,50
    resumo = continuar(motor_proprio, execucao_id, concorrencia=2, fabrica=usar(acima))
    assert (resumo.estado, resumo.concluidas) == ("interrompida", 0)
    assert "acima do pior caso declarado" in resumo.motivo
    conferir_parada(motor_proprio, execucao_id)

    # O que foi gasto continua contado.
    gasto = saldo(motor_proprio, execucao_id)[0]
    assert gasto in (D(5), D(10))
    resumo = continuar(motor_proprio, execucao_id, max_entrada=2_000_000, fabrica=usar(acima))
    assert resumo.estado == "concluida"
    conferir_completa(motor_proprio, execucao_id, 6)
    assert saldo(motor_proprio, execucao_id) == (gasto + 30, 0)


def test_maximo_novo_sem_modelo_declarado_e_recusado(motor_proprio):
    execucao_id = nova(motor_proprio, 1)
    with pytest.raises(ErroPrecos, match="exigem declarar o modelo"):
        continuar(motor_proprio, execucao_id, max_saida=5, fabrica=usar())


def test_agente_que_deixa_de_iniciar_interrompe_com_motivo(motor_proprio):
    class SemInicio(Agente):
        def iniciar(self):
            raise ErroConfiguracaoAgente("Módulo do agente não encontrado: sumiu")

    execucao_id = nova(motor_proprio, 3)
    resumo = continuar(motor_proprio, execucao_id, fabrica=lambda *_: SemInicio())
    assert resumo.estado == "interrompida"
    assert resumo.motivo == "O agente não iniciou. Módulo do agente não encontrado: sumiu"
    assert gravadas(motor_proprio, execucao_id) == []


def test_erro_do_cliente_simulado_interrompe_sem_culpar_o_agente(motor_proprio, monkeypatch):
    def quebrar(self, historico):
        raise LookupError("conteúdo que não deve ser gravado")

    execucao_id = nova(motor_proprio, 3)
    with monkeypatch.context() as troca:
        troca.setattr(UsuarioRoteirizado, "falar", quebrar)
        resumo = continuar(motor_proprio, execucao_id, fabrica=usar())
    assert (resumo.estado, resumo.motivo) == ("interrompida", "Erro no Crivo: LookupError.")
    assert continuar(motor_proprio, execucao_id, fabrica=usar()).concluidas == 3


def test_segundo_continuar_ao_mesmo_tempo_e_recusado(motor_proprio):
    execucao_id = nova(motor_proprio, 1)
    ocupado, liberar = threading.Event(), threading.Event()

    def esperar(mensagem, agente):
        ocupado.set()
        assert liberar.wait(20)
        return "ok"

    with ThreadPoolExecutor(1) as outra:
        primeira = outra.submit(continuar, motor_proprio, execucao_id, fabrica=usar(esperar))
        try:
            assert ocupado.wait(20)
            with pytest.raises(ErroExecucao, match="já está rodando em outro processo"):
                continuar(motor_proprio, execucao_id, fabrica=usar())
        finally:
            liberar.set()
        assert primeira.result(timeout=20).estado == "concluida"
    conferir_completa(motor_proprio, execucao_id, 1)


# pg_locks mostra o servidor inteiro; só vale mexer no banco temporário deste teste.
DERRUBAR_TRAVA = text("""
    SELECT pg_terminate_backend(pid)
    FROM pg_locks JOIN pg_database ON pg_database.oid = pg_locks.database
    WHERE locktype = 'advisory' AND granted AND datname = current_database()
""")


@contextmanager
def outra_conexao(url):
    """Fora do pool do motor, para não ser derrubada com as dele."""
    motor = create_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with motor.connect() as conexao:
        yield conexao


@pytest.mark.parametrize("ponto", [1, 6, 15])
def test_conexoes_derrubadas_interrompem_e_retomar_nao_duplica(motor_proprio, banco_proprio, ponto):
    execucao_id = nova(motor_proprio, 10, lados="AB", lado=LADO_PAGO, teto=D(1000), precos=PRECOS)
    contagem = []

    def derrubar(conversa):
        contagem.append(conversa)
        if len(contagem) == ponto:
            with outra_conexao(banco_proprio) as conexao:
                conexao.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                    )
                )

    def demorar(mensagem, agente):
        time.sleep(0.02)
        return cobrar()(mensagem, agente)

    resumo = continuar(
        motor_proprio, execucao_id, concorrencia=4, ao_concluir=derrubar, fabrica=usar(demorar)
    )
    motor_proprio.dispose()  # as conexões do teste também caíram
    assert resumo.estado == "interrompida"
    assert re.search("banco falhou|posse da execução caiu", resumo.motivo)
    assert "crivo:" not in resumo.motivo  # usuário e senha da URL
    assert ponto <= resumo.concluidas < 20
    assert pares_incompletos(motor_proprio, execucao_id) <= 4
    conferir_parada(motor_proprio, execucao_id)

    assert continuar(motor_proprio, execucao_id, fabrica=usar(cobrar())).concluidas == 20
    conferir_completa(motor_proprio, execucao_id, 20)


def test_queda_so_da_trava_corta_e_permite_retomar(motor_proprio, banco_proprio):
    execucao_id = nova(motor_proprio, 3)

    def derrubar_e_travar(mensagem, agente):
        with outra_conexao(banco_proprio) as conexao:
            conexao.execute(DERRUBAR_TRAVA)
        agente.travar()

    inicio = time.monotonic()
    resumo = continuar(motor_proprio, execucao_id, concorrencia=1, fabrica=usar(derrubar_e_travar))
    assert time.monotonic() - inicio < 5
    assert (resumo.estado, resumo.concluidas) == ("interrompida", 0)
    assert resumo.motivo == "A conexão que garantia a posse da execução caiu."
    conferir_parada(motor_proprio, execucao_id)
    assert continuar(motor_proprio, execucao_id, fabrica=usar()).estado == "concluida"
    conferir_completa(motor_proprio, execucao_id, 3)


def test_quem_perde_a_trava_nao_mexe_na_execucao_que_outro_assumiu(motor_proprio, banco_proprio):
    execucao_id = nova(motor_proprio, 3)
    with outra_conexao(banco_proprio) as outro_processo:

        def assumir_e_travar(mensagem, agente):
            outro_processo.execute(DERRUBAR_TRAVA)
            chave = f"execucao:{execucao_id}"
            outro_processo.execute(select(func.pg_advisory_lock(func.hashtextextended(chave, 0))))
            agente.travar()

        with pytest.raises(ErroExecucao, match="outro processo a assumiu"):
            continuar(motor_proprio, execucao_id, concorrencia=1, fabrica=usar(assumir_e_travar))
    with Session(motor_proprio) as sessao:
        assert sessao.get(Execucao, execucao_id).estado == "rodando"
        estados = sessao.scalars(select(Tarefa.estado).order_by(Tarefa.ordem)).all()
        assert estados == ["rodando", "pendente", "pendente"]
    assert continuar(motor_proprio, execucao_id, fabrica=usar()).concluidas == 3
    conferir_completa(motor_proprio, execucao_id, 3)


@pytest.mark.parametrize("com_erro_proprio", [False, True])
def test_estado_final_que_nao_grava_nao_esconde_a_causa(motor_proprio, com_erro_proprio):
    execucao_id = nova(motor_proprio, 6)

    def renomear(de, para):
        with motor_proprio.begin() as conexao:
            conexao.execute(text(f"ALTER TABLE {de} RENAME TO {para}"))

    def estragar(conversa):
        renomear("execucao", "sumida")
        if com_erro_proprio:
            raise RuntimeError("tela")

    def demorar(mensagem, agente):
        time.sleep(0.1)
        return "ok"

    esperado = (RuntimeError, "tela") if com_erro_proprio else (ErroExecucao, "pode ser retomada")
    with pytest.raises(esperado[0], match=esperado[1]) as erro:
        continuar(
            motor_proprio, execucao_id, concorrencia=1, ao_concluir=estragar, fabrica=usar(demorar)
        )
    if not com_erro_proprio:
        assert "ProgrammingError" in str(erro.value)
        assert "SELECT" not in str(erro.value)
    renomear("sumida", "execucao")
    with Session(motor_proprio) as sessao:
        assert sessao.get(Execucao, execucao_id).estado == "rodando"
    assert continuar(motor_proprio, execucao_id, fabrica=usar()).concluidas == 6
    conferir_completa(motor_proprio, execucao_id, 6)
