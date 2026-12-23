import uuid
from decimal import Decimal

import pytest
from sqlalchemy import event
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session

from crivo.banco.modelos import Chamada, Conversa, Execucao, Tarefa, Turno, Veredito
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.banco.resumo import Resumo, UsoPapel, resumir
from crivo.cenarios import Cenario


def novo_cenario() -> Cenario:
    # O banco é compartilhado e aqui o commit é de verdade: cada teste usa cenários próprios.
    return Cenario.model_validate(
        {
            "id": f"resumo-{uuid.uuid4().hex}",
            "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
            "objetivo": "Pedir dois x-salada.",
            "limite_turnos": 10,
            "criterios": [{"id": "sem-promessa", "tipo": "texto", "nao_contem": "grátis"}],
        }
    )


def montar(
    motor,
    tarefas=(("A", 0, 1, "concluida"),),
    chamadas=(),
    vereditos=("passou",),
    lados="A",
    **campos,
) -> uuid.UUID:
    """Grava uma execução. Cada tarefa é (lado, cenário, repetição, estado)."""
    with Session(motor) as sessao, sessao.begin():
        quantos = max((cenario for _, cenario, _, _ in tarefas), default=-1) + 1
        versoes = [registrar_versao(sessao, novo_cenario()).id for _ in range(quantos)]
        execucao = criar_execucao(
            sessao,
            lados={lado: DadosLado(f"modulo:{lado.lower()}") for lado in lados},
            rotulo="teste",
            semente=42,
        )
        for campo, valor in campos.items():
            setattr(execucao, campo, valor)
        gravadas = []
        for ordem, (lado, cenario, repeticao, estado) in enumerate(tarefas):
            comum = {
                "execucao_id": execucao.id,
                "cenario_versao_id": versoes[cenario],
                "ordem": ordem,
                "semente": 7,
                "tentativa": 1,
            }
            tarefa = Tarefa(lado=lado, repeticao=repeticao, estado=estado, **comum)
            sessao.add(tarefa)
            sessao.flush()
            gravadas.append(tarefa)
            if estado == "concluida":
                sessao.add(
                    Conversa(
                        tarefa_id=tarefa.id,
                        encerramento="satisfeito",
                        estado_final={},
                        turnos=[
                            Turno(ordem=i, papel="agente", texto="Oi", chamadas=[])
                            for i in range(3)
                        ],
                        vereditos=[novo_veredito(f"c{i}", r) for i, r in enumerate(vereditos)],
                        **comum,
                    )
                )
        for dados in chamadas:
            sessao.add(nova_chamada(gravadas[dados.get("tarefa", 0)], dados))
        return execucao.id


def novo_veredito(criterio: str, resultado: str, versao: str = "texto-1") -> Veredito:
    return Veredito(
        criterio_id=criterio,
        tipo="texto",
        avaliador_versao=versao,
        resultado=resultado,
        evidencia="não apareceu",
    )


def nova_chamada(tarefa: Tarefa, dados: dict) -> Chamada:
    campos = {"tentativa": 1, "papel": "agente", "turno": 1, "estado": "concluida"} | dados
    campos.pop("tarefa", None)
    return Chamada(execucao_id=tarefa.execucao_id, tarefa_id=tarefa.id, lado=tarefa.lado, **campos)


def ler(motor, execucao_id: uuid.UUID) -> Resumo:
    with Session(motor) as sessao:
        resumo = resumir(sessao, execucao_id)
    assert resumo is not None
    return resumo


def unico_papel(motor, *chamadas: dict) -> UsoPapel:
    (uso,) = ler(motor, montar(motor, chamadas=chamadas)).papeis
    return uso


def informada(custo: str, entrada: int = 100, saida: int = 20, **extra) -> dict:
    return {
        "modelo": "ficticio-1",
        "custo": Decimal(custo),
        "debitado": Decimal(custo),
        "tokens_entrada": entrada,
        "tokens_saida": saida,
    } | extra


def test_execucao_inexistente_devolve_none(motor):
    with Session(motor) as sessao:
        assert resumir(sessao, uuid.uuid4()) is None


def test_execucao_sem_chamadas_como_a_migrada_da_fase_1(motor):
    execucao_id = montar(motor, estado="falhou", motivo="Não terminou antes da migração 0002.")
    assert ler(motor, execucao_id) == Resumo(
        execucao_id=execucao_id,
        estado="falhou",
        motivo="Não terminou antes da migração 0002.",
        rotulo="teste",
        repeticoes=1,
        moeda="USD",
        teto=None,
        gasto=Decimal(0),
        reservado=Decimal(0),
        total=1,
        concluidas=1,
        pares=None,
        pares_completos=None,
        criterios={"A": (1, 0, 0)},
        agentes={"A": "modulo:a"},
        papeis=(),
    )


def test_execucao_sem_tarefas(motor):
    resumo = ler(motor, montar(motor, tarefas=(), lados="AB"))
    assert (resumo.total, resumo.concluidas, resumo.pares, resumo.pares_completos) == (0, 0, 0, 0)
    assert resumo.criterios == {"A": (0, 0, 0), "B": (0, 0, 0)}


def test_sem_nenhum_uso_informado_tudo_e_desconhecido(motor):
    uso = unico_papel(motor, {}, {})
    assert uso == UsoPapel("A", "agente", (), 2, None, 2, Decimal(0), None, None, 2, None, None)


def test_soma_o_que_foi_informado_e_conta_o_que_falta(motor):
    uso = unico_papel(
        motor,
        informada("0.02"),
        {"modelo": "ficticio-1", "debitado": Decimal("0.05")},
    )
    assert (uso.custo, uso.sem_custo) == (Decimal("0.02"), 1)
    assert (uso.tokens_entrada, uso.tokens_saida, uso.sem_tokens) == (100, 20, 1)
    assert uso.debitado_sem_confirmacao == Decimal("0.05")
    assert uso.modelos == ("ficticio-1",)


def test_uso_com_so_um_dos_tokens_conta_como_incompleto(motor):
    uso = unico_papel(motor, {"tokens_entrada": 10})
    assert (uso.tokens_entrada, uso.tokens_saida, uso.sem_tokens) == (10, None, 1)


def test_custo_zero_informado_continua_zero(motor):
    uso = unico_papel(motor, informada("0", 0, 0))
    assert uso.custo is not None and uso.custo == 0
    assert (uso.tokens_entrada, uso.tokens_saida) == (0, 0)
    assert (uso.sem_custo, uso.sem_tokens) == (0, 0)


def test_tentativa_interrompida_entra_no_custo_e_nao_nos_criterios(motor):
    execucao_id = montar(
        motor,
        tarefas=[("A", 0, 1, "concluida"), ("A", 1, 1, "pendente")],
        chamadas=[
            informada("0.01"),
            informada("0.02", tentativa=2),
            informada("0.04", tarefa=1),
            {"tarefa": 1, "estado": "orfa", "debitado": Decimal("0.5")},
        ],
    )
    resumo = ler(motor, execucao_id)
    assert (resumo.total, resumo.concluidas) == (2, 1)
    assert resumo.criterios == {"A": (1, 0, 0)}
    assert resumo.papeis[0].custo == Decimal("0.07")
    assert resumo.papeis[0].debitado_sem_confirmacao == Decimal("0.5")


def test_latencia_usa_so_as_chamadas_concluidas(motor):
    # Ordenadas: 100, 200, 300, 400. Mediana: 250. p95: posição 2,85, ou 300 + 0,85 x 100 = 385.
    uso = unico_papel(
        motor,
        *({"latencia_ms": ms} for ms in (400, 100, 300, 200)),
        {"latencia_ms": None},
        {"latencia_ms": 60_000, "estado": "falhou"},
        {"latencia_ms": 60_000, "estado": "orfa"},
    )
    assert uso.latencia_mediana_ms == pytest.approx(250)
    assert uso.latencia_p95_ms == pytest.approx(385)


def test_varios_turnos_e_criterios_nao_multiplicam_os_valores(motor):
    execucao_id = montar(
        motor,
        tarefas=[("A", 0, 1, "concluida"), ("A", 1, 1, "concluida")],
        chamadas=[informada("0.01", tarefa=t, turno=n) for t in (0, 1) for n in (1, 2, 3)],
        vereditos=("passou", "passou", "falhou", "nao_avaliavel"),
    )
    resumo = ler(motor, execucao_id)
    assert (resumo.total, resumo.concluidas) == (2, 2)
    assert resumo.criterios == {"A": (4, 2, 2)}
    assert (resumo.papeis[0].chamadas, resumo.papeis[0].custo) == (6, Decimal("0.06"))
    assert resumo.papeis[0].tokens_entrada == 600


def test_criterio_reavaliado_vale_o_ultimo_veredito(motor):
    execucao_id = montar(motor, vereditos=("falhou",))
    with Session(motor) as sessao, sessao.begin():
        conversa = sessao.query(Conversa).filter_by(execucao_id=execucao_id).one()
        conversa.vereditos.append(novo_veredito("c0", "passou", "texto-2"))
    assert ler(motor, execucao_id).criterios == {"A": (1, 0, 0)}


def test_separa_por_lado_e_papel(motor):
    execucao_id = montar(
        motor,
        tarefas=[("B", 0, 1, "concluida"), ("A", 0, 1, "concluida")],
        lados="AB",
        chamadas=[
            informada("0.03", papel="juiz", tarefa=0),
            informada("0.02", papel="agente", tarefa=0, modelo="b"),
            informada("0.02", papel="agente", tarefa=0, modelo="a"),
            informada("0", papel="simulador", tarefa=1, modelo="roteiro"),
            informada("0.01", papel="agente", tarefa=1),
        ],
    )
    papeis = ler(motor, execucao_id).papeis
    assert [(u.lado, u.papel, u.modelos, u.custo) for u in papeis] == [
        ("A", "agente", ("ficticio-1",), Decimal("0.01")),
        ("A", "simulador", ("roteiro",), Decimal(0)),
        ("B", "agente", ("a", "b"), Decimal("0.04")),
        ("B", "juiz", ("ficticio-1",), Decimal("0.03")),
    ]


def test_conta_pares_completos_e_cada_repeticao_e_um_par(motor):
    # Cenário 0 com duas repetições e cenários 1 a 3 com uma: cinco pares.
    pares = [(0, 1), (0, 2), (1, 1), (2, 1), (3, 1)]
    estados_b = ["concluida", "concluida", "concluida", "rodando", "pendente"]
    tarefas = [("A", c, r, "concluida") for c, r in pares[:4]] + [("A", 3, 1, "pendente")]
    tarefas += [("B", c, r, e) for (c, r), e in zip(pares, estados_b, strict=True)]
    resumo = ler(motor, montar(motor, tarefas=tarefas, lados="AB"))
    assert (resumo.pares, resumo.pares_completos) == (5, 3)
    assert (resumo.total, resumo.concluidas) == (10, 7)
    assert resumo.agentes == {"A": "modulo:a", "B": "modulo:b"}


def test_le_um_unico_instante_mesmo_com_gravacao_no_meio(motor):
    execucao_id = montar(motor, chamadas=[informada("0.01")], gasto=Decimal("0.01"))
    gravou = []

    def gravar_no_meio(conexao, cursor, comando, *_):
        if gravou or "FROM execucao" not in comando:
            return
        gravou.append(True)
        with Session(motor) as outra, outra.begin():
            outra.get_one(Execucao, execucao_id).gasto = Decimal("0.03")
            tarefa = outra.query(Tarefa).filter_by(execucao_id=execucao_id).one()
            outra.add(nova_chamada(tarefa, informada("0.02")))

    event.listen(motor, "after_cursor_execute", gravar_no_meio)
    try:
        durante = ler(motor, execucao_id)
    finally:
        event.remove(motor, "after_cursor_execute", gravar_no_meio)
    assert gravou
    assert (durante.gasto, durante.papeis[0].custo) == (Decimal("0.01"), Decimal("0.01"))
    depois = ler(motor, execucao_id)
    assert (depois.gasto, depois.papeis[0].custo) == (Decimal("0.03"), Decimal("0.03"))


def test_recusa_transacao_aberta_e_deixa_a_sessao_livre_para_gravar(motor):
    execucao_id = montar(motor)
    with Session(motor) as sessao:
        resumir(sessao, execucao_id)
        sessao.get_one(Execucao, execucao_id).rotulo = "outro"
        with pytest.raises(InvalidRequestError):
            resumir(sessao, execucao_id)
        sessao.commit()
        assert resumir(sessao, execucao_id).rotulo == "outro"
