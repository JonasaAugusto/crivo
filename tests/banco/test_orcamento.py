"""Teto de custo com disputa de verdade e com o PostgreSQL como fiscal."""

import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from crivo.adaptadores import AgenteFuncao
from crivo.banco.fila import (
    TarefaPerdida,
    TarefaRetirada,
    criar_tarefas,
    devolver_tarefa,
    planejar_tarefas,
    retirar_tarefa,
)
from crivo.banco.modelos import CenarioVersao, Chamada, Execucao
from crivo.banco.orcamento import (
    absorver_orfas,
    espaco_definitivamente_esgotado,
    liquidar,
    reservar,
)
from crivo.banco.repositorio import DadosLado, criar_execucao
from crivo.banco.resumo import resumir
from crivo.cenarios import Cenario
from crivo.contratos import (
    FalaCliente,
    FalaInvalida,
    PararConversa,
    RespostaAgente,
    SimuladorIndisponivel,
    SimuladorInstavel,
    Uso,
)
from crivo.conversa import conversar
from crivo.medidor import FalhaDoMotor, LimiteDeclaradoExcedido, MedidorBanco, TetoAtingido
from crivo.precos import PERFIL_ROTEIRO, ErroPrecos, PerfilChamada, Preco, TabelaPrecos
from crivo.texto_resumo import formatar_resumo
from crivo.usuario_simulado import UsuarioRoteirizado

D = Decimal


def preparar(motor, *, teto: str | None = "1", tarefas: int = 1) -> list[TarefaRetirada]:
    """Cria uma execução e devolve as tarefas dela, já retiradas."""
    with Session(motor) as sessao, sessao.begin():
        versao = CenarioVersao(cenario_id=f"teto-{uuid.uuid4().hex}", numero=1, hash="h")
        versao.conteudo = {}
        sessao.add(versao)
        execucao = criar_execucao(
            sessao,
            lados={"A": DadosLado("m:f")},
            rotulo=None,
            semente=1,
            repeticoes=tarefas,
            teto=None if teto is None else D(teto),
        )
        planejadas = planejar_tarefas(
            [(versao.cenario_id, versao.id)], semente=1, lados=("A",), repeticoes=tarefas
        )
        criar_tarefas(sessao, execucao.id, planejadas)
        return [retirar_tarefa(sessao, execucao.id) for _ in range(tarefas)]


def pedir(motor, tarefa, maximo: str, papel="agente"):
    with Session(motor) as sessao, sessao.begin():
        return reservar(sessao, tarefa, papel=papel, turno=1, modelo="m", maximo=D(maximo))


def acertar(motor, tarefa, reserva, custo: str | None, estado="concluida", uso=None):
    with Session(motor) as sessao, sessao.begin():
        custo = None if custo is None else D(custo)
        return liquidar(sessao, tarefa, reserva, estado=estado, uso=uso, custo=custo, latencia_ms=5)


def absorver(motor, tarefa, *filtro) -> int:
    with Session(motor) as sessao, sessao.begin():
        return absorver_orfas(sessao, tarefa.execucao_id, *filtro)


def saldo(motor, tarefa) -> tuple[Decimal, Decimal]:
    """Gasto e reservado."""
    with Session(motor) as sessao:
        consulta = select(Execucao.gasto, Execucao.reservado)
        return tuple(sessao.execute(consulta.where(Execucao.id == tarefa.execucao_id)).one())


def chamadas(motor, tarefa) -> list[Chamada]:
    with Session(motor) as sessao:
        consulta = select(Chamada).where(Chamada.execucao_id == tarefa.execucao_id)
        return list(sessao.scalars(consulta.order_by(Chamada.id)))


def test_16_threads_nunca_passam_do_teto(banco_proprio):
    motor = create_engine(banco_proprio, pool_size=16)
    with motor.begin() as conexao:
        # Conferida pelo PostgreSQL em cada gravação: vale para todos os instantes.
        conexao.execute(
            text("ALTER TABLE execucao ADD CONSTRAINT teto CHECK (gasto + reservado <= teto)")
        )
    tarefas = preparar(motor, teto="10", tarefas=16)
    largada = threading.Barrier(16, timeout=20)
    negadas = []

    def disputar(indice: int) -> None:
        tarefa, sorteio = tarefas[indice], random.Random(indice)  # noqa: S311
        largada.wait()
        while True:
            maximo = D(sorteio.randint(1, 100_000_000)).scaleb(-8)
            papel = sorteio.choice(["agente", "simulador", "juiz"])
            reserva = pedir(motor, tarefa, str(maximo), papel)
            if reserva is None:
                negadas.append(indice)
                with Session(motor) as sessao:
                    if espaco_definitivamente_esgotado(sessao, tarefa.execucao_id, maximo):
                        return
                time.sleep(0.005)
                continue
            if sorteio.random() < 0.2:
                acertar(motor, tarefa, reserva, None, "falhou")
            else:
                custo = D(sorteio.randint(0, int(maximo.scaleb(8)))).scaleb(-8)
                acertar(motor, tarefa, reserva, str(custo))

    with ThreadPoolExecutor(16) as threads:
        futuras = [threads.submit(disputar, indice) for indice in range(16)]
        for futura in futuras:
            futura.result(timeout=40)

    gasto, reservado = saldo(motor, tarefas[0])
    with Session(motor) as sessao:
        total, papeis = sessao.execute(
            select(func.sum(Chamada.debitado), func.count(Chamada.papel.distinct()))
        ).one()
    motor.dispose()
    assert reservado == 0
    assert gasto == total
    assert D(9) < gasto <= D(10)
    assert papeis == 3
    assert negadas


def test_reserva_ocupa_o_espaco_ate_o_acerto(motor):
    (tarefa,) = preparar(motor, teto="1")
    reserva = pedir(motor, tarefa, "0.6")
    assert saldo(motor, tarefa) == (0, D("0.6"))
    assert pedir(motor, tarefa, "0.40000001") is None
    with Session(motor) as sessao:
        assert not espaco_definitivamente_esgotado(sessao, tarefa.execucao_id, D(1))
        assert espaco_definitivamente_esgotado(sessao, tarefa.execucao_id, D("1.00000001"))
    assert acertar(motor, tarefa, reserva, "0.1") == D("0.1")
    assert saldo(motor, tarefa) == (D("0.1"), 0)
    assert pedir(motor, tarefa, "0.9") is not None  # o teto exato é permitido
    assert len(chamadas(motor, tarefa)) == 2  # a negada não deixa registro


def test_sem_teto_tambem_reserva_e_registra(motor):
    (tarefa,) = preparar(motor, teto=None)
    reserva = pedir(motor, tarefa, "1000")
    assert saldo(motor, tarefa) == (0, 1000)
    with Session(motor) as sessao:
        assert not espaco_definitivamente_esgotado(sessao, tarefa.execucao_id, D(10**9))
    acertar(motor, tarefa, reserva, "3", uso=Uso("m\x00-novo", 7, 8))
    (chamada,) = chamadas(motor, tarefa)
    assert (chamada.estado, chamada.modelo) == ("concluida", "m\ufffd-novo")
    assert (chamada.custo, chamada.debitado) == (3, 3)
    assert (chamada.tokens_entrada, chamada.tokens_saida, chamada.latencia_ms) == (7, 8, 5)
    assert (chamada.lado, chamada.papel, chamada.tentativa) == ("A", "agente", 1)


def test_acertar_duas_vezes_nao_muda_valores(motor):
    (tarefa,) = preparar(motor)
    reserva = pedir(motor, tarefa, "0.5")
    acertar(motor, tarefa, reserva, "0.2")
    with pytest.raises(TarefaPerdida, match="já foi acertada"):
        acertar(motor, tarefa, reserva, "0.3")
    assert saldo(motor, tarefa) == (D("0.2"), 0)
    assert chamadas(motor, tarefa)[0].custo == D("0.2")


def test_orfa_vira_gasto_integral_uma_unica_vez(motor):
    (tarefa,) = preparar(motor)
    reserva = pedir(motor, tarefa, "0.3")
    pedir(motor, tarefa, "0.2")
    assert absorver(motor, tarefa) == 2
    assert absorver(motor, tarefa) == 0
    assert saldo(motor, tarefa) == (D("0.5"), 0)
    with pytest.raises(TarefaPerdida):
        acertar(motor, tarefa, reserva, "0.1")
    assert saldo(motor, tarefa) == (D("0.5"), 0)
    gravadas = [(c.estado, c.custo, c.debitado) for c in chamadas(motor, tarefa)]
    assert gravadas == [("orfa", None, D("0.3")), ("orfa", None, D("0.2"))]


def test_absorver_so_uma_tarefa(motor):
    primeira, segunda = preparar(motor, tarefas=2)
    pedir(motor, primeira, "0.3")
    pedir(motor, segunda, "0.2")
    assert absorver(motor, primeira, primeira.id) == 1
    assert saldo(motor, primeira) == (D("0.3"), D("0.2"))


def test_tentativa_antiga_nao_reserva_mas_acerta_o_que_gastou(motor):
    (tarefa,) = preparar(motor)
    reserva = pedir(motor, tarefa, "0.3")
    with Session(motor) as sessao, sessao.begin():
        assert devolver_tarefa(sessao, tarefa)
        nova = retirar_tarefa(sessao, tarefa.execucao_id)
    with pytest.raises(TarefaPerdida):
        pedir(motor, tarefa, "0.1")
    assert saldo(motor, tarefa) == (0, D("0.3"))
    acertar(motor, tarefa, reserva, "0.1")
    assert saldo(motor, tarefa) == (D("0.1"), 0)
    assert pedir(motor, nova, "0.1") is not None


# Medidor

TABELA = TabelaPrecos("USD", {"pago": Preco(D(1000), D(2000)), "caro": Preco(D(10**5), D(10**5))})
# Pior caso: 100 x 0,001 + 100 x 0,002 = 0,3.
PAGO = PerfilChamada("pago", TABELA.modelos["pago"], 100, 100)


def medidor_de(
    motor, tarefa, agente=PAGO, parar=None, tabela=TABELA, simulador=PERFIL_ROTEIRO
) -> MedidorBanco:
    perfis = {"agente": agente, "simulador": simulador, "juiz": PAGO}
    return MedidorBanco(motor, tarefa, perfis, tabela, parar or threading.Event())


def responder(uso: Uso | None):
    return lambda: RespostaAgente("oi", (), uso)


@pytest.mark.parametrize(
    ("perfil", "uso", "custo", "debitado"),
    [
        pytest.param(PAGO, Uso("pago", 10, 20), "0.05", "0.05", id="informado"),
        pytest.param(PAGO, Uso(None, 10, 20), "0.05", "0.05", id="modelo-omitido"),
        pytest.param(PAGO, Uso("pago", 0, 0), "0", "0", id="zero-informado"),
        pytest.param(PAGO, None, None, "0.3", id="ausente"),
        pytest.param(PAGO, Uso("pago", 10, None), None, "0.3", id="incompleto"),
        pytest.param(PAGO, Uso("outro", 10, 20), None, "0.3", id="modelo-sem-preco"),
        pytest.param(PerfilChamada(), None, None, "0", id="nao-declarado"),
        pytest.param(PerfilChamada(), Uso("pago", 10, 20), "0.05", "0.05", id="so-informado"),
        pytest.param(PerfilChamada(), Uso("roteiro", 0, 0), None, "0", id="agente-diz-roteiro"),
    ],
)
def test_custo_e_debito_de_cada_situacao(motor, perfil, uso, custo, debitado):
    (tarefa,) = preparar(motor, teto=None)
    medidor_de(motor, tarefa, perfil).medir("agente", 1, responder(uso))
    (chamada,) = chamadas(motor, tarefa)
    assert chamada.estado == "concluida"
    assert chamada.custo == (None if custo is None else D(custo))
    assert chamada.debitado == D(debitado)
    assert saldo(motor, tarefa) == (D(debitado), 0)


def test_chamada_que_falha_debita_a_reserva_e_cada_tentativa_reserva_de_novo(motor):
    (tarefa,) = preparar(motor)
    medidor = medidor_de(motor, tarefa)
    reservas_vistas = []

    def instavel():
        reservas_vistas.append(saldo(motor, tarefa))
        if len(reservas_vistas) < 3:
            raise ConnectionError("fora do ar")
        return RespostaAgente("oi", (), Uso("pago", 10, 20))

    for _ in range(2):
        with pytest.raises(ConnectionError):
            medidor.medir("juiz", 1, instavel)
    medidor.medir("juiz", 1, instavel)
    # A reserva já está gravada, e visível para outra conexão, durante a chamada.
    assert reservas_vistas == [(0, D("0.3")), (D("0.3"), D("0.3")), (D("0.6"), D("0.3"))]
    gravadas = [(c.papel, c.estado, c.custo, c.debitado) for c in chamadas(motor, tarefa)]
    assert gravadas == [
        ("juiz", "falhou", None, D("0.3")),
        ("juiz", "falhou", None, D("0.3")),
        ("juiz", "concluida", D("0.05"), D("0.05")),
    ]


def test_teto_definitivo_nao_chama(motor):
    (tarefa,) = preparar(motor, teto="0.29")
    with pytest.raises(TetoAtingido, match="0.3"):
        medidor_de(motor, tarefa).medir("agente", 1, lambda: pytest.fail("não podia chamar"))
    assert chamadas(motor, tarefa) == []


def test_espera_o_espaco_ocupado_por_outra_reserva(motor):
    primeira, segunda = preparar(motor, teto="0.5", tarefas=2)
    ocupada = pedir(motor, primeira, "0.4")
    with ThreadPoolExecutor(1) as threads:
        medidor = medidor_de(motor, segunda)
        futura = threads.submit(medidor.medir, "agente", 1, responder(Uso("pago", 10, 20)))
        time.sleep(0.2)
        assert not futura.done()
        acertar(motor, primeira, ocupada, "0.1")
        assert futura.result(timeout=5).texto == "oi"
    assert saldo(motor, primeira) == (D("0.15"), 0)


def test_quem_espera_sai_logo_quando_parar_e_acionado(motor):
    primeira, segunda = preparar(motor, teto="0.5", tarefas=2)
    pedir(motor, primeira, "0.4")
    parar = threading.Event()
    with ThreadPoolExecutor(1) as threads:
        medidor = medidor_de(motor, segunda, parar=parar)
        futura = threads.submit(medidor.medir, "agente", 1, responder(None))
        time.sleep(0.2)
        assert not futura.done()
        parar.set()
        with pytest.raises(PararConversa, match="interrompida"):
            futura.result(timeout=1)
    assert len(chamadas(motor, primeira)) == 1


@pytest.mark.parametrize("uso", [Uso("pago", 100, 101), Uso("caro", 100, 100)])
def test_custo_acima_do_declarado_e_gravado_e_para(motor, uso):
    (tarefa,) = preparar(motor)
    with pytest.raises(LimiteDeclaradoExcedido, match="acima do pior caso"):
        medidor_de(motor, tarefa).medir("agente", 1, responder(uso))
    (chamada,) = chamadas(motor, tarefa)
    assert chamada.custo == chamada.debitado > D("0.3")
    assert saldo(motor, tarefa) == (chamada.custo, 0)


def test_ctrl_c_debita_a_reserva_e_se_propaga(motor):
    (tarefa,) = preparar(motor)

    def interromper():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        medidor_de(motor, tarefa).medir("agente", 1, interromper)
    assert chamadas(motor, tarefa)[0].estado == "falhou"
    assert saldo(motor, tarefa) == (D("0.3"), 0)


def test_perfil_ausente_ou_incompleto(motor):
    (tarefa,) = preparar(motor)
    medidor = MedidorBanco(motor, tarefa, {}, TABELA, threading.Event())
    with pytest.raises(FalhaDoMotor, match="juiz"):
        medidor.medir("juiz", 1, responder(None))
    with pytest.raises(ErroPrecos, match="máximos"):
        medidor_de(motor, tarefa, PerfilChamada("pago", TABELA.modelos["pago"]))


# Conversa inteira


def cenario_de_dois_turnos() -> Cenario:
    return Cenario.model_validate(
        {
            "id": "medida",
            "persona": {"nome": "Cliente Exemplo", "descricao": "Fictício."},
            "objetivo": "Testar.",
            "limite_turnos": 5,
            "criterios": [{"id": "c", "tipo": "texto", "contem": "x"}],
            "roteiro": {
                "abertura": ["oi"],
                "respostas": [
                    {"quando": ["siga"], "falas": ["segui"]},
                    {"quando": ["tchau"], "falas": ["Até!"], "encerra": "satisfeito"},
                ],
            },
        }
    )


def conversar_medido(motor, tarefa, funcao, **opcoes):
    cenario = cenario_de_dois_turnos()
    return conversar(
        cenario,
        AgenteFuncao(funcao),
        UsuarioRoteirizado(cenario, 1),
        conversa_id="c",
        semente=1,
        medidor=medidor_de(motor, tarefa, **opcoes),
    )


def agente_que_informa(mensagem, contexto):
    time.sleep(0.02)
    return RespostaAgente("siga" if mensagem == "oi" else "tchau", (), Uso("pago", 10, 20))


def test_conversa_medida_e_lida_pelo_resumo(motor):
    (tarefa,) = preparar(motor)
    assert conversar_medido(motor, tarefa, agente_que_informa).encerramento == "satisfeito"
    gravadas = chamadas(motor, tarefa)
    assert [(c.papel, c.turno) for c in gravadas] == [
        ("simulador", 1),
        ("agente", 1),
        ("simulador", 2),
        ("agente", 2),
        ("simulador", 3),
    ]
    assert all((c.modelo, c.custo, c.debitado) == ("roteiro", 0, 0) for c in gravadas[::2])
    assert all(c.latencia_ms >= 15 for c in gravadas[1::2])

    with Session(motor) as sessao:
        resumo = resumir(sessao, tarefa.execucao_id)
    assert (resumo.gasto, resumo.reservado, resumo.teto) == (D("0.1"), 0, 1)
    agente, simulador = resumo.papeis
    assert (agente.papel, agente.modelos, agente.chamadas) == ("agente", ("pago",), 2)
    assert (agente.custo, agente.sem_custo) == (D("0.1"), 0)
    assert (agente.tokens_entrada, agente.tokens_saida, agente.sem_tokens) == (20, 40, 0)
    assert agente.latencia_mediana_ms >= 15
    assert (simulador.modelos, simulador.chamadas, simulador.custo) == (("roteiro",), 3, 0)
    assert "roteiro, sem LLM" in formatar_resumo(resumo)


def test_resumo_mostra_nao_informado_quando_o_agente_nao_declara_nada(motor):
    (tarefa,) = preparar(motor, teto=None)
    conversar_medido(motor, tarefa, lambda m, c: "tchau", agente=PerfilChamada())
    with Session(motor) as sessao:
        resumo = resumir(sessao, tarefa.execucao_id)
    agente = resumo.papeis[0]
    assert (agente.custo, agente.sem_custo, agente.debitado_sem_confirmacao) == (None, 1, 0)
    assert (agente.tokens_entrada, agente.sem_tokens) == (None, 1)
    assert "não informado" in formatar_resumo(resumo)


def test_agente_que_falha_continua_sendo_erro_do_agente(motor):
    (tarefa,) = preparar(motor)
    resultado = conversar_medido(motor, tarefa, lambda m, c: 1 / 0)
    assert resultado.encerramento == "erro_agente"
    assert "ZeroDivisionError" in resultado.erro
    chamada = chamadas(motor, tarefa)[-1]
    assert (chamada.estado, chamada.custo, chamada.debitado) == ("falhou", None, D("0.3"))
    assert chamada.latencia_ms is not None


def test_teto_no_meio_da_conversa_nao_vira_erro_do_agente(motor):
    (tarefa,) = preparar(motor, teto="0.32")
    with pytest.raises(TetoAtingido):
        conversar_medido(motor, tarefa, agente_que_informa)
    assert saldo(motor, tarefa) == (D("0.05"), 0)


def test_posse_perdida_nao_vira_erro_do_agente(motor):
    (tarefa,) = preparar(motor)
    with Session(motor) as sessao, sessao.begin():
        devolver_tarefa(sessao, tarefa)
    with pytest.raises(FalhaDoMotor, match="não vale mais"):
        conversar_medido(motor, tarefa, agente_que_informa)


def test_conexao_derrubada_no_acerto_deixa_a_reserva_para_a_retomada(motor):
    (tarefa,) = preparar(motor)
    # Uma conexão só: a do acerto é a mesma da reserva, que o agente derruba no meio.
    fragil = create_engine(motor.url, pool_size=1, max_overflow=0)
    with fragil.connect() as conexao:
        pid = conexao.scalar(select(func.pg_backend_pid()))

    def derrubar(mensagem, contexto):
        with motor.connect() as conexao:
            conexao.execute(select(func.pg_terminate_backend(pid)))
        return "tchau"

    with pytest.raises(FalhaDoMotor) as erro:
        conversar_medido(fragil, tarefa, derrubar)
    fragil.dispose()
    assert str(erro.value) == "O banco falhou ao registrar o custo da chamada (OperationalError)."
    assert chamadas(motor, tarefa)[-1].estado == "reservada"
    assert saldo(motor, tarefa) == (0, D("0.3"))
    assert absorver(motor, tarefa) == 1
    assert saldo(motor, tarefa) == (D("0.3"), 0)


def test_banco_fora_do_ar_na_reserva_nao_vira_erro_do_agente_nem_mostra_a_conexao(motor):
    (tarefa,) = preparar(motor)

    def recusar():
        raise OperationalError("postgresql://crivo:segredo@host", {}, Exception("segredo"))

    fora = create_engine("postgresql+psycopg://", creator=recusar)
    with pytest.raises(FalhaDoMotor) as erro:
        conversar_medido(fora, tarefa, agente_que_informa)
    assert "segredo" not in str(erro.value)
    assert erro.value.__suppress_context__


# Falas descartadas do cliente por LLM


def conversar_com_cliente(motor, tarefa, *itens, **opcoes):
    """O cliente pago dá os itens em ordem, lançando os que são erros."""
    fila = list(itens)

    class Cliente:
        def falar(self, historico):
            item = fila.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    return conversar(
        cenario_de_dois_turnos(),
        AgenteFuncao(lambda m, c: "siga"),
        Cliente(),
        conversa_id="c",
        semente=1,
        medidor=medidor_de(motor, tarefa, agente=PerfilChamada(), simulador=PAGO),
        **opcoes,
    )


def do_cliente(motor, tarefa):
    return [
        (c.estado, c.tokens_entrada, c.tokens_saida, c.custo, c.debitado)
        for c in chamadas(motor, tarefa)
        if c.papel == "simulador"
    ]


FIM = FalaCliente("valeu", "satisfeito", Uso("pago", 10, 20))


def test_fala_descartada_com_uso_debita_o_custo_real(motor):
    (tarefa,) = preparar(motor)
    itens = (FalaInvalida("a", Uso("pago", 10, 30)), FalaInvalida("b", Uso(None, 0, 0)), FIM)
    assert conversar_com_cliente(motor, tarefa, *itens).encerramento == "satisfeito"
    assert do_cliente(motor, tarefa) == [
        ("falhou", 10, 30, D("0.07"), D("0.07")),
        ("falhou", 0, 0, 0, 0),
        ("concluida", 10, 20, D("0.05"), D("0.05")),
    ]
    assert saldo(motor, tarefa) == (D("0.12"), 0)


@pytest.mark.parametrize(
    ("falha", "tokens"),
    [
        (FalaInvalida("sem uso"), None),
        (FalaInvalida("incompleto", Uso("pago", 10, None)), 10),
        (SimuladorInstavel("fora do ar"), None),
    ],
)
def test_falha_do_cliente_sem_uso_debita_a_reserva_inteira(motor, falha, tokens):
    (tarefa,) = preparar(motor)
    conversar_com_cliente(motor, tarefa, falha, FIM, esperar=lambda s: None)
    assert do_cliente(motor, tarefa)[0] == ("falhou", tokens, None, None, D("0.3"))
    assert saldo(motor, tarefa) == (D("0.35"), 0)


def test_provedor_que_nao_volta_debita_as_tres_reservas(motor):
    (tarefa,) = preparar(motor)
    with pytest.raises(SimuladorIndisponivel):
        conversar_com_cliente(
            motor, tarefa, *[SimuladorInstavel("fora")] * 3, esperar=lambda s: None
        )
    assert do_cliente(motor, tarefa) == [("falhou", None, None, None, D("0.3"))] * 3
    assert saldo(motor, tarefa) == (D("0.9"), 0)


def test_fala_descartada_acima_do_declarado_e_gravada_e_para(motor):
    (tarefa,) = preparar(motor)
    with pytest.raises(LimiteDeclaradoExcedido, match="simulador"):
        conversar_com_cliente(motor, tarefa, FalaInvalida("a", Uso("pago", 100, 101)), FIM)
    assert do_cliente(motor, tarefa) == [("falhou", 100, 101, D("0.302"), D("0.302"))]
    assert saldo(motor, tarefa) == (D("0.302"), 0)


def test_teto_vale_para_cada_tentativa(motor):
    (tarefa,) = preparar(motor, teto="0.6")
    with pytest.raises(TetoAtingido):
        conversar_com_cliente(motor, tarefa, *[FalaInvalida("sem uso")] * 3)
    assert len(do_cliente(motor, tarefa)) == 2
    assert saldo(motor, tarefa) == (D("0.6"), 0)
