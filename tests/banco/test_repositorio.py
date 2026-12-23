import math
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import get_args

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crivo.banco.modelos import CenarioVersao, Conversa, Execucao, Turno, Veredito
from crivo.banco.repositorio import (
    criar_execucao,
    finalizar_execucao,
    gravar_conversa,
    registrar_versao,
)
from crivo.cenarios import Cenario, hash_cenario
from crivo.contratos import ChamadaFerramenta, Encerramento, ResultadoConversa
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
    return criar_execucao(sessao, agente="modulo:funcao", rotulo=None, semente=42)


def gravar(sessao: Session, execucao: Execucao, versao: CenarioVersao, **extra) -> Conversa:
    campos = {"ordem": 0, "resultado": resultado(), "vereditos": [veredito()]} | extra
    return gravar_conversa(sessao, execucao_id=execucao.id, cenario_versao_id=versao.id, **campos)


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
        gravar(sessao, execucao, versao, ordem=1, vereditos=[veredito(), veredito("x", "talvez")])
    # Mesmo que quem chama trate o erro e confirme o resto, nada da conversa fica.
    sessao.commit()
    da_execucao = select(Conversa.id).where(Conversa.execucao_id == execucao.id)
    assert sessao.scalars(da_execucao).all() == [anterior.id]
    assert total(sessao, Turno, Turno.conversa_id.in_(da_execucao)) == len(TURNOS)
    assert total(sessao, Veredito, Veredito.conversa_id.in_(da_execucao)) == 1
    assert total(sessao, Veredito, Veredito.criterio_id == "x") == 0


def test_mesma_versao_nao_entra_duas_vezes_na_execucao(sessao):
    versao = registrar_versao(sessao, novo_cenario())
    execucao = nova_execucao(sessao)
    gravar(sessao, execucao, versao)
    with pytest.raises(IntegrityError):
        gravar(sessao, execucao, versao, ordem=1)
    gravar(sessao, nova_execucao(sessao), versao)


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


@pytest.mark.parametrize("estado", ["concluida", "falhou"])
def test_execucao_comeca_rodando_e_termina_uma_vez(sessao, estado):
    execucao = nova_execucao(sessao)
    sessao.refresh(execucao)
    assert (execucao.modo, execucao.estado, execucao.terminada_em) == ("simulado", "rodando", None)
    finalizar_execucao(sessao, execucao.id, estado)
    sessao.refresh(execucao)
    assert execucao.estado == estado
    assert execucao.terminada_em >= execucao.criada_em
    with pytest.raises(ValueError, match="não está rodando"):
        finalizar_execucao(sessao, execucao.id, "concluida")


def test_repositorio_nao_faz_commit(motor):
    with Session(motor) as sessao:
        execucao_id = nova_execucao(sessao).id
    with Session(motor) as sessao:
        assert sessao.get(Execucao, execucao_id) is None
