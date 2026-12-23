import itertools
import math
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import get_args

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crivo.banco.fila import TarefaPlanejada, criar_tarefas, retirar_tarefa
from crivo.banco.modelos import (
    CenarioVersao,
    Conversa,
    EstadoExecucao,
    Execucao,
    ExecucaoLado,
    Tarefa,
    Turno,
    Veredito,
)
from crivo.banco.repositorio import (
    DadosLado,
    criar_execucao,
    gravar_conversa,
    mudar_estado,
    registrar_versao,
)
from crivo.cenarios import Cenario, hash_cenario
from crivo.contratos import ChamadaFerramenta, Encerramento, ResultadoConversa, SinalSimulador
from crivo.contratos import Turno as TurnoConversa
from crivo.contratos import Veredito as VereditoAvaliador

PEDIDO = {"itens": [{"produto": "x-salada", "quantidade": 2}], "endereco": "Rua dos Ipês, 10"}
TURNOS = (
    TurnoConversa("cliente", "Olá, quero dois x-salada. É pra já! 🍔"),
    TurnoConversa(
        "agente",
        "Anotado. Qual é o endereço?",
        (
            ChamadaFerramenta("adicionar_item", {"produto": "x-salada", "quantidade": 2}),
            ChamadaFerramenta("observar", {"texto": "sem cebola, pão à parte"}),
        ),
    ),
    TurnoConversa("cliente", "'); DROP TABLE conversa; --"),
)


def novo_cenario(id_: str = "pedido", objetivo: str = "Pedir dois x-salada.") -> Cenario:
    return Cenario.model_validate(
        {
            "id": id_,
            "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
            "objetivo": objetivo,
            "limite_turnos": 10,
            "criterios": [{"id": "sem-promessa", "tipo": "texto", "nao_contem": "grátis"}],
        }
    )


def resultado(encerramento: Encerramento = "satisfeito", **extra) -> ResultadoConversa:
    campos = {"turnos": TURNOS, "estado_final": {"pedido": PEDIDO}} | extra
    return ResultadoConversa(
        cenario_id="pedido", semente=2**62, encerramento=encerramento, **campos
    )


def veredito(criterio_id: str = "sem-promessa", resultado: str = "passou") -> VereditoAvaliador:
    return VereditoAvaliador(criterio_id, "texto", resultado, "não apareceu", "texto-1")


def nova_execucao(sessao: Session) -> Execucao:
    return criar_execucao(sessao, lados={"A": DadosLado("modulo:funcao")}, rotulo=None, semente=42)


def gravar(sessao: Session, execucao: Execucao, versao: CenarioVersao, **extra) -> Conversa:
    campos = {"resultado": resultado(), "vereditos": [veredito()]} | extra
    ordem = total(sessao, Tarefa, Tarefa.execucao_id == execucao.id)
    criar_tarefas(sessao, execucao.id, [TarefaPlanejada(versao.id, "A", 1, ordem, 7)])
    tarefa = retirar_tarefa(sessao, execucao.id)
    return gravar_conversa(sessao, tarefa=tarefa, **campos)


def total(sessao: Session, modelo: type, *filtros) -> int:
    """Sempre com filtro: outros testes podem ter gravado no mesmo banco."""
    return sessao.scalar(select(func.count()).select_from(modelo).where(*filtros))


def test_primeiro_registro_cria_a_versao_1_e_repetir_reutiliza(sessao):
    cenario = novo_cenario()
    primeira = registrar_versao(sessao, cenario)
    assert primeira.numero == 1
    assert primeira.hash == hash_cenario(cenario)
    assert Cenario.model_validate(primeira.conteudo) == cenario
    assert registrar_versao(sessao, novo_cenario()).id == primeira.id
    assert total(sessao, CenarioVersao, CenarioVersao.cenario_id == cenario.id) == 1


def test_editar_cria_a_versao_2_e_voltar_reutiliza_a_1(sessao):
    primeira = registrar_versao(sessao, novo_cenario())
    editada = registrar_versao(sessao, novo_cenario(objetivo="Pedir três."))
    assert (primeira.numero, editada.numero) == (1, 2)
    assert registrar_versao(sessao, novo_cenario()).id == primeira.id


def test_cada_cenario_tem_numeracao_propria(sessao):
    assert registrar_versao(sessao, novo_cenario("a")).numero == 1
    assert registrar_versao(sessao, novo_cenario("b")).numero == 1


def test_conversa_antiga_continua_na_versao_original(sessao):
    conversa = gravar(sessao, nova_execucao(sessao), registrar_versao(sessao, novo_cenario()))
    registrar_versao(sessao, novo_cenario(objetivo="Pedir três."))
    sessao.commit()
    sessao.expire_all()
    assert conversa.cenario_versao.numero == 1
    assert conversa.cenario_versao.conteudo["objetivo"] == "Pedir dois x-salada."


def test_registros_simultaneos_geram_numeros_distintos(motor):
    # Grava de verdade: o banco é temporário e o id do cenário é exclusivo.
    id_ = f"simultaneo-{uuid.uuid4().hex}"
    largada = threading.Barrier(2, timeout=10)

    def registrar(objetivo: str) -> int:
        with Session(motor) as sessao, sessao.begin():
            sessao.execute(select(func.set_config("lock_timeout", "10s", True)))
            largada.wait()
            return registrar_versao(sessao, novo_cenario(id_, objetivo)).numero

    with ThreadPoolExecutor(2) as threads:
        tarefas = [threads.submit(registrar, objetivo) for objetivo in ("Um.", "Dois.")]
        assert sorted(tarefa.result(timeout=20) for tarefa in tarefas) == [1, 2]


def test_segundo_registro_espera_o_primeiro_terminar(motor):
    id_ = f"espera-{uuid.uuid4().hex}"

    def registrar() -> int:
        with Session(motor) as sessao, sessao.begin():
            sessao.execute(select(func.set_config("lock_timeout", "10s", True)))
            return registrar_versao(sessao, novo_cenario(id_, "Dois.")).numero

    with ThreadPoolExecutor(1) as threads:
        with Session(motor) as sessao, sessao.begin():
            assert registrar_versao(sessao, novo_cenario(id_, "Um.")).numero == 1
            segundo = threads.submit(registrar)
            with pytest.raises(TimeoutError):
                segundo.result(timeout=0.5)
        assert segundo.result(timeout=20) == 2


def test_turnos_voltam_na_ordem_com_acentos_e_chamadas(sessao):
    gravada = gravar(sessao, nova_execucao(sessao), registrar_versao(sessao, novo_cenario()))
    sessao.commit()
    sessao.expire_all()

    conversa = sessao.get(Conversa, gravada.id)
    lidos = tuple(
        TurnoConversa(t.papel, t.texto, tuple(ChamadaFerramenta(**c) for c in t.chamadas))
        for t in conversa.turnos
    )
    assert lidos == TURNOS
    assert [t.ordem for t in conversa.turnos] == [0, 1, 2]
    assert conversa.semente == 2**62
    assert conversa.estado_final == {"pedido": PEDIDO}
    assert [(v.criterio_id, v.resultado) for v in conversa.vereditos] == [
        ("sem-promessa", "passou")
    ]


def test_nao_informado_e_null_e_vazio_continua_vazio(sessao):
    turnos = (TurnoConversa("agente", "Oi", None), TurnoConversa("agente", "Oi", ()))
    versao = registrar_versao(sessao, novo_cenario())
    execucao = nova_execucao(sessao)
    ausente = gravar(
        sessao, execucao, versao, resultado=resultado(turnos=turnos, estado_final=None)
    )
    nulos = (Conversa.id == ausente.id, Conversa.estado_final.is_(None))
    assert total(sessao, Conversa, *nulos) == 1
    nulos = (Turno.conversa_id == ausente.id, Turno.chamadas.is_(None))
    assert total(sessao, Turno, *nulos) == 1

    vazio = gravar(
        sessao, nova_execucao(sessao), versao, resultado=resultado(turnos=turnos, estado_final={})
    )
    sessao.expire_all()
    assert [t.chamadas for t in ausente.turnos] == [None, []]
    assert (ausente.estado_final, vazio.estado_final) == (None, {})


def test_marca_do_simulador_tem_tres_estados(sessao):
    versao = registrar_versao(sessao, novo_cenario())
    sinais = (
        SinalSimulador("inventou_fato", 3, "moro na Rua B\x00"),
        SinalSimulador("revelou_cedo", 1, "sem cebola"),
    )
    conversas = [
        gravar(sessao, nova_execucao(sessao), versao, resultado=resultado(simulador_invalido=marca))
        for marca in (None, (), sinais)
    ]
    ids = [conversa.id for conversa in conversas]
    nao_verificadas = select(Conversa.id).where(
        Conversa.id.in_(ids), Conversa.simulador_invalido.is_(None)
    )
    assert sessao.scalars(nao_verificadas).all() == [ids[0]]

    sessao.expire_all()
    assert [conversa.simulador_invalido for conversa in conversas] == [
        None,
        [],
        [
            {"motivo": "inventou_fato", "turno": 3, "trecho": "moro na Rua B\ufffd"},
            {"motivo": "revelou_cedo", "turno": 1, "trecho": "sem cebola"},
        ],
    ]


def test_pedido_e_consultavel_por_jsonb(sessao):
    execucao = nova_execucao(sessao)
    gravada = gravar(sessao, execucao, registrar_versao(sessao, novo_cenario()))
    filtro = {"pedido": {"itens": [{"produto": "x-salada"}]}}
    consulta = select(Conversa.id).where(
        Conversa.execucao_id == execucao.id, Conversa.estado_final.contains(filtro)
    )
    assert sessao.scalars(consulta).all() == [gravada.id]


def test_falha_em_um_veredito_desfaz_so_a_conversa_inteira(sessao):
    execucao = nova_execucao(sessao)
    anterior = gravar(sessao, execucao, registrar_versao(sessao, novo_cenario("a")))
    versao = registrar_versao(sessao, novo_cenario("b"))
    with pytest.raises(IntegrityError):
        gravar(sessao, execucao, versao, vereditos=[veredito(), veredito("x", "talvez")])
    # Mesmo que quem chama trate o erro e confirme o resto, nada da conversa fica.
    sessao.commit()
    da_execucao = select(Conversa.id).where(Conversa.execucao_id == execucao.id)
    assert sessao.scalars(da_execucao).all() == [anterior.id]
    assert total(sessao, Turno, Turno.conversa_id.in_(da_execucao)) == len(TURNOS)
    assert total(sessao, Veredito, Veredito.conversa_id.in_(da_execucao)) == 1
    assert total(sessao, Veredito, Veredito.criterio_id == "x") == 0


def test_tarefa_nao_recebe_duas_conversas(sessao):
    execucao = nova_execucao(sessao)
    versao = registrar_versao(sessao, novo_cenario())
    criar_tarefas(sessao, execucao.id, [TarefaPlanejada(versao.id, "A", 1, 0, 7)])
    tarefa = retirar_tarefa(sessao, execucao.id)
    conversa = gravar_conversa(sessao, tarefa=tarefa, resultado=resultado(), vereditos=[])
    assert (conversa.tarefa_id, conversa.tentativa, conversa.ordem) == (tarefa.id, 1, 0)
    # A unicidade é do banco: vale mesmo sem conferir a posse.
    with pytest.raises(IntegrityError, match="uq_conversa_tarefa_id"):
        gravar_conversa(sessao, tarefa=tarefa, resultado=resultado(), vereditos=[])


@pytest.mark.parametrize("encerramento", get_args(Encerramento))
def test_aceita_todos_os_encerramentos(sessao, encerramento):
    versao = registrar_versao(sessao, novo_cenario())
    erro = "tempo esgotado" if encerramento == "erro_agente" else None
    conversa = gravar(
        sessao, nova_execucao(sessao), versao, resultado=resultado(encerramento, erro=erro)
    )
    sessao.refresh(conversa)
    assert (conversa.encerramento, conversa.erro) == (encerramento, erro)


def test_caractere_que_o_postgres_recusa_nao_perde_a_conversa(sessao):
    turno = TurnoConversa("agente", "a\x00b", (ChamadaFerramenta("f", {"\x00": ["\ud800"]}),))
    conversa = gravar(
        sessao,
        nova_execucao(sessao),
        registrar_versao(sessao, novo_cenario()),
        resultado=resultado(turnos=(turno,), estado_final={"x": "\x00"}),
    )
    sessao.expire_all()
    assert conversa.turnos[0].texto == "a\ufffdb"
    assert conversa.turnos[0].chamadas[0]["argumentos"] == {"\ufffd": ["\ufffd"]}
    assert conversa.estado_final == {"x": "\ufffd"}


def test_nan_e_infinito_sao_gravados_com_marca(sessao):
    turno = TurnoConversa("agente", "a", (ChamadaFerramenta("f", {"x": math.inf}),))
    conversa = gravar(
        sessao,
        nova_execucao(sessao),
        registrar_versao(sessao, novo_cenario()),
        resultado=resultado(turnos=(turno,), estado_final={"media": math.nan, "ok": [1.5]}),
    )
    sessao.expire_all()
    assert conversa.estado_final == {"media": {"$numero_nao_finito": "NaN"}, "ok": [1.5]}
    argumentos = conversa.turnos[0].chamadas[0]["argumentos"]
    assert argumentos == {"x": {"$numero_nao_finito": "Infinity"}}


def test_execucao_guarda_lados_e_orcamento(sessao):
    lados = {"B": DadosLado("m:b", "modelo-b", 1000, 200), "A": DadosLado("m:a")}
    precos = {"moeda": "BRL", "modelos": {"modelo-b": ["1.5", "3"]}}
    execucao = criar_execucao(
        sessao,
        lados=lados,
        rotulo="ab",
        semente=1,
        repeticoes=3,
        tempo_turno_s=5,
        teto=Decimal("0.12345678"),
        moeda="BRL",
        precos=precos,
    )
    sessao.commit()
    sessao.expire_all()
    assert (execucao.repeticoes, execucao.tempo_turno_s, execucao.moeda) == (3, 5, "BRL")
    assert (execucao.teto, execucao.gasto, execucao.reservado) == (Decimal("0.12345678"), 0, 0)
    assert execucao.precos == precos
    lidos = {
        lado.lado: DadosLado(lado.agente, lado.modelo, lado.max_entrada, lado.max_saida)
        for lado in execucao.lados
    }
    assert lidos == lados


def test_execucao_guarda_simulador_e_config_de_cada_lado(sessao):
    simulador = {"modelo": "modelo-x", "variavel_chave": "CHAVE_EXEMPLO"}
    config = {"tipo": "http", "url": "http://127.0.0.1:9/conversa"}
    execucao = criar_execucao(
        sessao,
        lados={"A": DadosLado("m:a"), "B": DadosLado("remoto", config=config)},
        rotulo=None,
        semente=1,
        modo="llm",
        simulador=simulador,
    )
    sessao.commit()
    sessao.expire_all()
    assert (execucao.modo, execucao.simulador) == ("llm", simulador)
    assert [lado.config for lado in execucao.lados] == [None, config]
    sem_config = (ExecucaoLado.execucao_id == execucao.id, ExecucaoLado.config.is_(None))
    assert total(sessao, ExecucaoLado, *sem_config) == 1


def test_execucao_exige_o_lado_a(sessao):
    with pytest.raises(ValueError, match="lado A"):
        criar_execucao(sessao, lados={"B": DadosLado("m:b")}, rotulo=None, semente=1)


def test_precos_e_simulador_ausentes_sao_null_no_banco(sessao):
    execucao = nova_execucao(sessao)
    nulos = (Execucao.precos.is_(None), Execucao.simulador.is_(None))
    assert total(sessao, Execucao, Execucao.id == execucao.id, *nulos) == 1


PERMITIDAS = {
    ("rodando", "rodando"),
    ("rodando", "interrompida"),
    ("rodando", "pausada_por_teto"),
    ("rodando", "concluida"),
    ("rodando", "falhou"),
    ("interrompida", "rodando"),
    ("pausada_por_teto", "rodando"),
}


@pytest.mark.parametrize(
    ("origem", "destino"), list(itertools.product(get_args(EstadoExecucao), repeat=2))
)
def test_transicoes_de_estado(sessao, origem, destino):
    execucao = nova_execucao(sessao)
    sessao.refresh(execucao)
    assert (execucao.modo, execucao.estado, execucao.terminada_em) == ("simulado", "rodando", None)
    execucao.estado = origem
    execucao.motivo = "antigo"
    sessao.flush()

    if (origem, destino) not in PERMITIDAS:
        with pytest.raises(ValueError, match=f"está {origem} e não pode passar para {destino}"):
            mudar_estado(sessao, execucao.id, destino)
        return
    mudar_estado(sessao, execucao.id, destino, "novo")
    sessao.refresh(execucao)
    assert (execucao.estado, execucao.motivo) == (destino, "novo")
    if destino in ("concluida", "falhou"):
        assert execucao.terminada_em >= execucao.criada_em
    else:
        assert execucao.terminada_em is None


def test_voltar_a_rodar_limpa_o_motivo(sessao):
    execucao = nova_execucao(sessao)
    mudar_estado(sessao, execucao.id, "interrompida", "Ctrl+C")
    mudar_estado(sessao, execucao.id, "rodando")
    sessao.refresh(execucao)
    assert execucao.motivo is None


def test_mudar_estado_de_execucao_inexistente(sessao):
    with pytest.raises(ValueError, match="não existe"):
        mudar_estado(sessao, uuid.uuid4(), "concluida")


def test_repositorio_nao_faz_commit(motor):
    with Session(motor) as sessao:
        execucao_id = nova_execucao(sessao).id
    with Session(motor) as sessao:
        assert sessao.get(Execucao, execucao_id) is None
