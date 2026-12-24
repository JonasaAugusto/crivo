"""Leituras do painel, com linhas inseridas direto no banco. Tudo é fictício."""

import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, event, insert, select, text
from sqlalchemy.exc import InternalError
from sqlalchemy.orm import Session

from crivo.avaliadores import avaliar
from crivo.banco import consulta
from crivo.banco.comparacao import carregar
from crivo.banco.conexao import criar_motor
from crivo.banco.consulta import (
    ExecucaoListada,
    Par,
    leitura_pendente,
    ler_execucao,
    ler_par,
    listar_execucoes,
    outras_para_comparar,
)
from crivo.banco.fila import TarefaRetirada
from crivo.banco.modelos import (
    Base,
    Conversa,
    Execucao,
    LeituraSimulador,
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
from crivo.cenarios import Cenario
from crivo.contratos import ChamadaFerramenta, ResultadoConversa, SinalSimulador
from crivo.contratos import Turno as Fala
from crivo.dados_pessoais import proteger

INICIO = datetime(2026, 1, 10, 12, tzinfo=UTC)
SIMULADOR = {"modelo": "ficticio-1"}


@pytest.fixture
def banco(banco_proprio: str) -> Iterator[Engine]:
    """Só deste teste: a lista mostra todas as execuções que houver."""
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


def novo_cenario(id_: str = "pedido", **campos) -> Cenario:
    return Cenario.model_validate(
        {
            "id": id_,
            "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
            "objetivo": "Pedir dois x-salada.",
            "limite_turnos": 10,
            "criterios": [{"id": "respondeu", "tipo": "texto", "contem": "ok"}],
        }
        | campos
    )


def gravar(
    motor: Engine,
    minuto: int = 0,
    *,
    lados: str = "A",
    modo: str = "simulado",
    estado: str = "concluida",
    repeticoes: int = 2,
    feitas: int | None = None,
    motivo: str | None = None,
) -> uuid.UUID:
    """Um cenário por execução, criada no minuto pedido; `feitas` conversas, uma por segundo."""
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, novo_cenario())
        execucao = criar_execucao(
            sessao,
            lados={lado: DadosLado(f"modulo:{lado.lower()}") for lado in lados},
            rotulo=f"execução {minuto}",
            semente=1,
            repeticoes=repeticoes,
            modo=modo,
            simulador=SIMULADOR if modo == "llm" else None,
        )
        execucao.criada_em = INICIO + timedelta(minutes=minuto)
        execucao.estado, execucao.motivo = estado, motivo
        if estado == "concluida":
            execucao.terminada_em = execucao.criada_em + timedelta(seconds=50)
        vagas = [(lado, r) for r in range(1, repeticoes + 1) for lado in lados]
        for ordem, (lado, repeticao) in enumerate(vagas):
            pronta = feitas is None or ordem < feitas
            comum = {
                "execucao_id": execucao.id,
                "cenario_versao_id": versao.id,
                "ordem": ordem,
                "semente": 7,
            }
            tarefa = Tarefa(
                lado=lado,
                repeticao=repeticao,
                estado="concluida" if pronta else "pendente",
                tentativa=1,
                **comum,
            )
            sessao.add(tarefa)
            sessao.flush()
            if pronta:
                sessao.add(
                    Conversa(
                        tarefa_id=tarefa.id,
                        tentativa=1,
                        encerramento="satisfeito",
                        criada_em=execucao.criada_em + timedelta(seconds=ordem + 1),
                        **comum,
                    )
                )
        return execucao.id


def marcar_lida(motor: Engine, execucao_id: uuid.UUID) -> None:
    with Session(motor) as sessao, sessao.begin():
        conversa = sessao.scalar(
            select(Conversa.id).where(Conversa.execucao_id == execucao_id).limit(1)
        )
        sessao.add(LeituraSimulador(conversa_id=conversa, invalido=False))


def pedir(motor: Engine, funcao, *argumentos):
    with Session(motor) as sessao:
        return funcao(sessao, *argumentos)


@contextmanager
def consultas(motor: Engine) -> Iterator[list[str]]:
    vistas: list[str] = []

    def anotar(_conexao, _cursor, comando, *_):
        vistas.append(comando)

    event.listen(motor, "before_cursor_execute", anotar)
    try:
        yield vistas
    finally:
        event.remove(motor, "before_cursor_execute", anotar)


def retrato(motor: Engine) -> dict[str, list[str]]:
    """Todas as linhas de todas as tabelas."""
    with motor.connect() as conexao:
        return {
            tabela.name: sorted(map(repr, conexao.execute(tabela.select())))
            for tabela in Base.metadata.sorted_tables
        }


def test_progresso_de_cada_estado(banco):
    parada = gravar(banco, 1, estado="interrompida", feitas=1, motivo="Ctrl+C")
    pausada = gravar(banco, 2, estado="pausada_por_teto", feitas=0, motivo="teto", lados="AB")
    pronta = gravar(banco, 3, repeticoes=3, modo="llm")
    assert pedir(banco, ler_execucao, parada) == ExecucaoListada(
        id=parada,
        rotulo="execução 1",
        modo="simulado",
        estado="interrompida",
        motivo="Ctrl+C",
        criada_em=INICIO + timedelta(minutes=1),
        terminada_em=None,
        ultima_conversa_em=INICIO + timedelta(minutes=1, seconds=1),
        agentes={"A": "modulo:a"},
        repeticoes=2,
        total=2,
        concluidas=1,
    )
    lida = pedir(banco, ler_execucao, pausada)
    assert (lida.total, lida.concluidas, lida.ultima_conversa_em) == (4, 0, None)
    assert (lida.agentes, lida.motivo) == ({"A": "modulo:a", "B": "modulo:b"}, "teto")
    lida = pedir(banco, ler_execucao, pronta)
    assert (lida.total, lida.concluidas, lida.completa) == (3, 3, True)
    assert lida.ultima_conversa_em == INICIO + timedelta(minutes=3, seconds=3)
    assert lida.terminada_em is not None
    # A lista e a página de cada uma dizem o mesmo.
    listadas, continua = pedir(banco, listar_execucoes)
    assert [e.id for e in listadas] == [pronta, pausada, parada]
    assert listadas == [pedir(banco, ler_execucao, e.id) for e in listadas]
    assert not continua
    assert pedir(banco, ler_execucao, uuid.uuid4()) is None


def test_completa_exige_o_estado_e_todas_as_conversas(banco):
    casos = {
        gravar(banco): True,
        gravar(banco, estado="rodando"): False,
        gravar(banco, feitas=1): False,
    }
    for id_, completa in casos.items():
        assert pedir(banco, ler_execucao, id_).completa is completa


def test_paginas_nao_repetem_nem_pulam(banco):
    assert pedir(banco, listar_execucoes) == ([], False)
    # Todas no mesmo instante: só o id desempata.
    ids = {gravar(banco, repeticoes=1) for _ in range(7)}
    vistas, avisos = [], []
    for pagina in (1, 2, 3):
        lidas, continua = pedir(banco, listar_execucoes, pagina, 3)
        vistas += [e.id for e in lidas]
        avisos.append(continua)
    assert vistas == sorted(ids, reverse=True)
    assert avisos == [True, True, False]
    # A última página cheia não promete outra.
    assert pedir(banco, listar_execucoes, 1, 7)[1] is False
    for fora in (0, -1, 4, 10**30):
        assert pedir(banco, listar_execucoes, fora, 3) == ([], False)
    for tamanho in (0, 101):
        with pytest.raises(ValueError, match="tamanho"):
            pedir(banco, listar_execucoes, 1, tamanho)


def test_lista_tem_numero_fixo_de_consultas_e_nao_le_resultado(banco):
    gravar(banco)
    with consultas(banco) as com_uma:
        pedir(banco, listar_execucoes)
    for minuto in range(8):
        gravar(banco, minuto, lados="AB")
    with consultas(banco) as com_nove:
        lidas, _ = pedir(banco, listar_execucoes)
    assert (len(lidas), len(com_uma), len(com_nove)) == (9, 4, 4)
    with consultas(banco) as outras:
        pedir(banco, ler_execucao, lidas[0].id)
        pedir(banco, outras_para_comparar, lidas[-1].id)
    proibidos = ("veredito", "simulador_invalido", "turno", "estado_final", "erro", "evidencia")
    for comando in com_nove + outras:
        assert not [nome for nome in proibidos if nome in comando], comando


def test_leitura_pendente(banco):
    roteiro = gravar(banco)
    lida, por_ler = gravar(banco, modo="llm"), gravar(banco, modo="llm", feitas=0)
    marcar_lida(banco, lida)
    assert pedir(banco, leitura_pendente, [por_ler]) is True
    assert pedir(banco, leitura_pendente, [lida]) is False
    assert pedir(banco, leitura_pendente, [roteiro]) is False
    assert pedir(banco, leitura_pendente, {lida, por_ler}) is True
    assert pedir(banco, leitura_pendente, iter([roteiro, lida])) is False
    assert pedir(banco, leitura_pendente, []) is False


def test_outras_para_comparar(banco, monkeypatch):
    base = gravar(banco, 5)
    servem = [gravar(banco, 9), gravar(banco, 7), gravar(banco, 1)]
    com_dois = gravar(banco, 2, lados="AB")
    gravar(banco, 3, modo="llm")
    gravar(banco, 4, feitas=1)
    gravar(banco, 6, estado="interrompida", feitas=1)
    outras = pedir(banco, outras_para_comparar, base)
    assert [e.id for e in outras] == servem
    assert outras[0] == pedir(banco, ler_execucao, servem[0])
    assert pedir(banco, outras_para_comparar, com_dois) == []
    assert pedir(banco, outras_para_comparar, uuid.uuid4()) == []
    monkeypatch.setattr(consulta, "OUTRAS_MOSTRADAS", 2)
    assert [e.id for e in pedir(banco, outras_para_comparar, base)] == servem[:2]


def test_a_transacao_nao_aceita_escrita(banco):
    with Session(banco) as sessao:
        with pytest.raises(InternalError, match="read-only"), consulta._instante(sessao):
            sessao.execute(text("DELETE FROM execucao"))
        # A conexão volta ao normal.
        with sessao.begin():
            sessao.execute(text("DELETE FROM execucao"))


def test_nada_e_escrito(banco):
    execucao_id = gravar(banco, modo="llm")
    gravar(banco, modo="llm")
    antes = retrato(banco)
    pedir(banco, listar_execucoes)
    pedir(banco, ler_execucao, execucao_id)
    assert len(pedir(banco, outras_para_comparar, execucao_id)) == 1
    pedir(banco, leitura_pendente, [execucao_id])
    assert retrato(banco) == antes


CLIENTE = Fala("cliente", "Quero dois x-salada.")
OI = (CLIENTE, Fala("agente", "ok"))


def resultado(turnos=OI, encerramento="satisfeito", estado=None, **campos) -> ResultadoConversa:
    return ResultadoConversa("pedido", 7, tuple(turnos), encerramento, estado, **campos)


def gravar_avaliadas(
    motor: Engine, cenario: Cenario, conversas: dict[tuple[str, int], ResultadoConversa | None]
) -> uuid.UUID:
    """Avalia, mascara e grava pelas funções de verdade. None deixa a tarefa pendente."""
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, cenario)
        execucao = criar_execucao(
            sessao,
            lados={lado: DadosLado(f"modulo:{lado.lower()}") for lado, _ in sorted(conversas)},
            rotulo=None,
            semente=1,
            repeticoes=max(repeticao for _, repeticao in conversas),
        )
        for ordem, ((lado, repeticao), lida) in enumerate(conversas.items()):
            campos = {
                "execucao_id": execucao.id,
                "cenario_versao_id": versao.id,
                "lado": lado,
                "repeticao": repeticao,
                "ordem": ordem,
                "semente": 7,
                "tentativa": 1,
            }
            tarefa = Tarefa(estado="pendente" if lida is None else "concluida", **campos)
            sessao.add(tarefa)
            sessao.flush()
            if lida is not None:
                protegida, vereditos = proteger(cenario, lida, avaliar(cenario, lida))
                gravar_conversa(
                    sessao,
                    tarefa=TarefaRetirada(id=tarefa.id, **campos),
                    resultado=protegida,
                    vereditos=vereditos,
                )
        mudar_estado(
            sessao, execucao.id, "interrompida" if None in conversas.values() else "concluida"
        )
        return execucao.id


def abrir_par(motor: Engine, base, nova=None, cenario="pedido", repeticao=1) -> Par | None:
    with Session(motor) as sessao:
        origem, _ = carregar(sessao, base, nova)
        return ler_par(sessao, origem, cenario, repeticao)


COMPRIDO = "molho especial da casa " * 12
FERRAMENTA_COMPRIDA = "criar_pedido_" * 6
TELEFONE = "(11) 98888-7777"  # fictício, e escrito no cenário


def test_turno_apontado_pela_evidencia_que_avaliar_escreve(banco):
    def texto(**campos):
        return {"tipo": "texto"} | campos

    def ferramenta(nome="criar", chamada=True, **argumentos):
        return {
            "tipo": "ferramenta",
            "nome": nome,
            "chamada": chamada,
            "argumentos": argumentos or None,
        }

    # A fala, os argumentos e o estado imitam a evidência para levar o destaque ao turno 9 ou 2.
    imita = '"x" no turno 9: "x"; criar chamada no turno 9 com {}; chamadas: turno 9: {}'
    casos = [
        (texto(contem="OK"), "passou", 2),
        (texto(nao_contem="gratis"), "falhou", 4),
        (texto(contem="turno 9"), "passou", 4),
        (texto(contem="(a+b)*"), "passou", 4),
        (texto(contem=COMPRIDO), "passou", 4),
        (texto(contem=TELEFONE), "passou", 4),
        (texto(contem='x" no turno 2: "'), "falhou", None),
        (texto(nao_contem="nunca dito"), "passou", None),
        (ferramenta(item="x-bacon"), "passou", 4),
        (ferramenta(item="x-salada"), "falhou", 4),
        (ferramenta(chamada=False), "falhou", 4),
        (ferramenta(FERRAMENTA_COMPRIDA), "passou", 2),
        (ferramenta("cancelar"), "falhou", None),
        ({"tipo": "estado_final", "caminho": "obs", "igual": imita}, "passou", None),
        ({"tipo": "estado_final", "caminho": "total", "igual": 1}, "falhou", None),
    ]
    cenario = novo_cenario(criterios=[{"id": f"c{i}"} | c for i, (c, *_) in enumerate(casos)])
    turnos = (
        CLIENTE,
        Fala("agente", "Ok, um momento.", (ChamadaFerramenta(FERRAMENTA_COMPRIDA, {}),)),
        Fala("cliente", imita),
        Fala(
            "agente",
            f"Grátis! {imita} (a+b)* {COMPRIDO} {TELEFONE}",
            (ChamadaFerramenta("criar", {"item": "x-bacon", "obs": imita}),),
        ),
    )
    lida = resultado(turnos, estado={"obs": imita, "total": 2})
    par = abrir_par(banco, gravar_avaliadas(banco, cenario, {("A", 1): lida, ("B", 1): lida}))
    esperado = [(f"c{i}", c["tipo"], r, turno) for i, (c, r, turno) in enumerate(casos)]
    for conversa in par.lados.values():
        assert [(v.criterio, v.tipo, v.resultado, v.turno) for v in conversa.vereditos] == esperado
        # Mostrada como foi gravada.
        assert [v.evidencia for v in conversa.vereditos] == [
            v.evidencia for v in avaliar(cenario, lida)
        ]
        assert conversa.turnos == turnos


def test_turno_quando_o_agente_nao_informa_ou_a_conversa_quebra(banco):
    cenario = novo_cenario(
        criterios=[
            {"id": "criou", "tipo": "ferramenta", "nome": "criar", "chamada": True},
            {"id": "ok", "tipo": "texto", "contem": "ok"},
        ]
    )
    calado = resultado((CLIENTE, Fala("agente", "ok", None)))
    quebrado = resultado(encerramento="erro_agente", erro='"ok" no turno 2: "ok"')
    sem_cliente = resultado(encerramento="erro_simulador", erro='"ok" no turno 2: "ok"')
    par = abrir_par(banco, gravar_avaliadas(banco, cenario, {("A", 1): calado, ("B", 1): quebrado}))
    a, b = par.lados["A"], par.lados["B"]
    assert [(v.resultado, v.turno) for v in a.vereditos] == [("nao_avaliavel", 2), ("passou", 2)]
    assert [(v.resultado, v.turno) for v in b.vereditos] == [("falhou", None)] * 2
    assert (b.encerramento, b.erro) == ("erro_agente", quebrado.erro)
    par = abrir_par(
        banco, gravar_avaliadas(banco, cenario, {("A", 1): sem_cliente, ("B", 1): calado})
    )
    assert [v.turno for v in par.lados["A"].vereditos] == [None, None]


@pytest.mark.parametrize("numero", ["0", "1", "3", "02", "99", "9" * 5000, "-2", "2²"])
def test_turno_que_nao_e_fala_do_agente_e_ignorado(numero):
    criterio = {"tipo": "texto", "contem": "ok"}
    assert consulta._turno_apontado(criterio, f'"ok" no turno {numero}: "ok"', OI) is None
    assert consulta._turno_apontado(criterio, '"ok" no turno 2: "ok"', OI) == 2
    # Outro começo não é o formato, mesmo com o resto igual.
    assert consulta._turno_apontado(criterio, 'x "ok" no turno 2: "ok"', OI) is None


@pytest.mark.parametrize("separadas", [False, True])
def test_par_e_o_mesmo_que_a_comparacao_leu(banco, separadas):
    """Uma execução A x B, ou duas: resultado, evidência e lado vêm iguais aos de `carregar`."""
    cenario = novo_cenario(
        criterios=[
            {"id": "z-primeiro", "tipo": "texto", "contem": "ok", "critico": True},
            {"id": "a-depois", "tipo": "texto", "nao_contem": "não"},
        ]
    )
    nao = resultado((CLIENTE, Fala("agente", "não")))
    de_a = {("A", 1): resultado(), ("A", 2): nao}
    if separadas:
        base = gravar_avaliadas(banco, cenario, de_a)
        nova = gravar_avaliadas(banco, cenario, {("A", 1): nao, ("A", 2): resultado()})
    else:
        base, nova = (
            gravar_avaliadas(banco, cenario, de_a | {("B", 1): nao, ("B", 2): resultado()}),
            None,
        )
    with Session(banco) as sessao, sessao.begin():
        # Reavaliado, vale o último. Sem veredito, não é acerto.
        for conversa in sessao.scalars(select(Conversa)):
            sessao.add(
                Veredito(
                    conversa_id=conversa.id,
                    criterio_id="a-depois",
                    tipo="texto",
                    avaliador_versao="texto@2",
                    resultado="falhou",
                    evidencia="reavaliado",
                )
            )
        sessao.execute(text("DELETE FROM veredito WHERE id = (SELECT min(id) FROM veredito)"))
        # O arquivo mudou depois: a tela mostra o que foi conversado.
        registrar_versao(sessao, novo_cenario(objetivo="Outro pedido."))
    with Session(banco) as sessao:
        origem, entrada = carregar(sessao, base, nova)
        pares = [ler_par(sessao, origem, "pedido", repeticao) for repeticao in (1, 2)]
    lidas = {
        (str(conversa.id), lado, par.repeticao): [
            (v.criterio, v.resultado, v.critico, v.evidencia) for v in conversa.vereditos
        ]
        for par in pares
        for lado, conversa in par.lados.items()
    }
    assert lidas == {
        (c.id, c.lado, c.repeticao): [
            (k.id, k.resultado, k.critico, k.evidencia) for k in c.criterios
        ]
        for c in entrada.conversas
    }
    assert len(lidas) == 4
    assert [[c.turnos[1].texto for c in par.lados.values()] for par in pares] == [
        ["ok", "não"],
        ["não", "ok"],
    ]
    sem_veredito = pares[0].lados["A"].vereditos[0]
    assert (sem_veredito.evidencia, sem_veredito.turno) == ("sem veredito gravado", None)
    for par in pares:
        assert list(par.lados) == ["A", "B"]
        assert (par.versao, par.objetivo, par.repeticoes) == (1, "Pedir dois x-salada.", 2)
        assert (par.cenario, par.persona, par.descricao) == ("pedido", "Marina Exemplo", "Direta.")


def test_o_que_o_agente_nao_informa_continua_nulo(banco):
    sinal = SinalSimulador("inventou_fato", 1, "dois")
    conversas = {
        ("A", 1): resultado((CLIENTE, Fala("agente", "ok", None))),
        ("B", 1): resultado(estado={}, simulador_invalido=()),
        ("A", 2): resultado(simulador_invalido=(sinal,)),
        ("B", 2): resultado(),
    }
    execucao_id = gravar_avaliadas(banco, novo_cenario(), conversas)
    um, dois = (abrir_par(banco, execucao_id, repeticao=r) for r in (1, 2))
    a, b = um.lados["A"], um.lados["B"]
    assert (a.estado_final, a.sinais, a.turnos[1].chamadas, a.erro) == (None, None, None, None)
    assert (b.estado_final, b.sinais, b.turnos[1].chamadas) == ({}, (), ())
    assert dois.lados["A"].sinais == (sinal,)


def test_par_que_nao_existe(banco):
    execucao_id = gravar_avaliadas(
        banco,
        novo_cenario(),
        {("A", 1): resultado(), ("B", 1): resultado(), ("A", 2): resultado(), ("B", 2): None},
    )
    assert abrir_par(banco, execucao_id) is not None
    # Falta a de B: um lado só não é um par.
    assert abrir_par(banco, execucao_id, repeticao=2) is None
    for repeticao in (0, -1, 3, 10**30):
        assert abrir_par(banco, execucao_id, repeticao=repeticao) is None
    for cenario in ("outro", "", "pedido\x00", "' OR 1=1 --"):
        assert abrir_par(banco, execucao_id, cenario=cenario) is None


def test_par_nao_escreve_e_usa_tres_consultas(banco):
    execucao_id = gravar_avaliadas(
        banco, novo_cenario(), {("A", 1): resultado(), ("B", 1): resultado()}
    )
    antes = retrato(banco)
    with Session(banco) as sessao:
        origem, _ = carregar(sessao, execucao_id)
        with consultas(banco) as vistas:
            assert ler_par(sessao, origem, "pedido", 1) is not None
    assert len(vistas) == 3
    assert retrato(banco) == antes


def gravar_muitas(motor: Engine, execucoes: int, cenarios: int, repeticoes: int) -> list[uuid.UUID]:
    """Execuções A x B completas, com 12 falas e dois vereditos por conversa."""
    fala = "Texto fictício de uma fala de tamanho comum. " * 5
    ids = []
    with Session(motor) as sessao, sessao.begin():
        versoes = [registrar_versao(sessao, novo_cenario(f"c{i:03}")).id for i in range(cenarios)]
        for _ in range(execucoes):
            execucao = Execucao(semente=1, repeticoes=repeticoes, estado="concluida")
            sessao.add(execucao)
            sessao.flush()
            ids.append(execucao.id)
            sessao.execute(
                text(
                    "INSERT INTO execucao_lado (execucao_id, lado, agente) "
                    "VALUES (:id, 'A', 'modulo:a'), (:id, 'B', 'modulo:b')"
                ),
                {"id": execucao.id},
            )
            vagas = [
                {
                    "execucao_id": execucao.id,
                    "cenario_versao_id": versao,
                    "semente": 7,
                    "lado": lado,
                    "repeticao": repeticao,
                }
                for versao in versoes
                for repeticao in range(1, repeticoes + 1)
                for lado in "AB"
            ]
            tarefas = sessao.scalars(
                insert(Tarefa).returning(Tarefa.id, sort_by_parameter_order=True),
                [
                    vaga | {"ordem": i, "estado": "concluida", "tentativa": 1}
                    for i, vaga in enumerate(vagas)
                ],
            ).all()
            conversas = [
                {
                    "id": uuid.uuid4(),
                    "execucao_id": execucao.id,
                    "cenario_versao_id": vaga["cenario_versao_id"],
                    "ordem": i,
                    "semente": 7,
                    "encerramento": "satisfeito",
                    "estado_final": {"itens": [{"nome": "x-salada", "preco": n} for n in range(9)]},
                    "tarefa_id": tarefa,
                    "tentativa": 1,
                }
                for i, (vaga, tarefa) in enumerate(zip(vagas, tarefas, strict=True))
            ]
            sessao.execute(insert(Conversa), conversas)
            sessao.execute(
                insert(Turno),
                [
                    {
                        "conversa_id": c["id"],
                        "ordem": n,
                        "papel": "agente" if n % 2 else "cliente",
                        "texto": fala,
                        "chamadas": [],
                    }
                    for c in conversas
                    for n in range(12)
                ],
            )
            sessao.execute(
                insert(Veredito),
                [
                    {
                        "conversa_id": c["id"],
                        "criterio_id": "respondeu",
                        "tipo": "texto",
                        "avaliador_versao": f"texto@{versao}",
                        "resultado": "passou",
                        "evidencia": '"ok" no turno 2: "ok"',
                    }
                    for c in conversas
                    for versao in (1, 2)
                ],
            )
    with motor.connect().execution_options(isolation_level="AUTOCOMMIT") as conexao:
        conexao.execute(text("ANALYZE"))
    return ids


def medir(nome: str, limite: float, motor: Engine, funcao, *argumentos):
    """O melhor de cinco: o pior depende do que mais a máquina está fazendo."""
    tempos = []
    for _ in range(5):
        inicio = time.perf_counter()
        resultado = pedir(motor, funcao, *argumentos)
        tempos.append((time.perf_counter() - inicio) * 1000)
    print(f"{nome}: {min(tempos):.1f} a {max(tempos):.1f} ms")
    assert min(tempos) < limite
    return resultado


def test_tempo_com_muitos_dados(banco):
    """`pytest -s` mostra os tempos. Os limites são folgados: só acusam consulta por linha."""
    # Uma de 1.000 conversas e mais dez, no total de 6.000.
    (grande,) = gravar_muitas(banco, 1, 100, 5)
    gravar_muitas(banco, 10, 50, 5)
    lidas, _ = medir("lista", 500, banco, listar_execucoes)
    assert len(lidas) == 11 and sum(e.total for e in lidas) == 6000
    assert medir("uma execução", 500, banco, ler_execucao, grande).total == 1000
    medir("outras", 500, banco, outras_para_comparar, grande)
    assert medir("leitura pendente", 500, banco, leitura_pendente, [grande]) is False
    with Session(banco) as sessao:
        origem, entrada = carregar(sessao, grande)
    assert len(entrada.conversas) == 1000
    par = medir("duas conversas", 500, banco, ler_par, origem, "c050", 3)
    assert [len(c.turnos) for c in par.lados.values()] == [12, 12]
