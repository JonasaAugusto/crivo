"""Leitura das conversas para a comparação, com linhas inseridas direto no banco."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session

from crivo import clientes_medidos
from crivo.banco.comparacao import ErroComparacao, ErroIncompativel, Origem, carregar
from crivo.banco.modelos import (
    Base,
    Chamada,
    Conversa,
    Execucao,
    Tarefa,
    Veredito,
)
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import Cenario
from crivo.clientes_medidos import ClienteMedido
from crivo.comparacao import ConversaAvaliada, CriterioAvaliado, Entrada, comparar
from crivo.regra import RegraComparacao, para_json

D = Decimal
REGRA = para_json(RegraComparacao())
SIMULADOR = {
    "formato": 1,
    "tipo": "simulador",
    "url": "http://127.0.0.1:11434/v1",
    "modelo": "ficticio-1",
    "temperatura": 0.7,
    "contexto": 8192,
    "raciocinio": None,
    "chave_env": "CRIVO_CHAVE_SECRETA",
    "versao_prompt": "cliente@1",
    "versao_verificador": "simulador@1",
}
MEDIDO = ClienteMedido(
    modelo="ficticio-1",
    temperatura=0.7,
    contexto=8192,
    raciocinio=None,
    versao_prompt="cliente@1",
    versao_verificador="simulador@1",
    medido_em="2026-12-24",
    execucoes=(),
)


def novo_cenario(id_: str | None = None, **campos) -> Cenario:
    # O banco é compartilhado e aqui o commit é de verdade: cada teste usa cenários próprios.
    return Cenario.model_validate(
        {
            "id": id_ or f"comparacao-{uuid.uuid4().hex}",
            "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
            "objetivo": "Pedir dois x-salada.",
            "limite_turnos": 10,
            "criterios": [
                {"id": "respondeu", "tipo": "texto", "contem": "ok"},
                {"id": "sem-promessa", "tipo": "texto", "nao_contem": "grátis", "critico": True},
            ],
        }
        | campos
    )


def gravar(motor, cenarios, conversas=None, *, lados="A", agente="modulo", **campos) -> uuid.UUID:
    """Uma tarefa por cenário, repetição e lado.

    `conversas` traz as que não são comuns, por (lado, posição do cenário, repetição): None deixa
    a tarefa pendente. As outras passam em tudo, sem nenhuma chamada.
    """
    conversas = conversas or {}
    with Session(motor) as sessao, sessao.begin():
        versoes = [(c, registrar_versao(sessao, c).id) for c in cenarios]
        dados = {
            "lados": {lado: DadosLado(f"{agente}:{lado.lower()}") for lado in lados},
            "rotulo": None,
            "semente": 42,
            "regra": REGRA,
        }
        execucao = criar_execucao(sessao, **dados | campos)
        execucao.estado = "concluida"
        ordem = 0
        for posicao, (cenario, versao_id) in enumerate(versoes):
            for repeticao in range(1, execucao.repeticoes + 1):
                for lado in lados:
                    propria = conversas.get((lado, posicao, repeticao), {})
                    if propria is None:
                        execucao.estado = "interrompida"
                    comum = {
                        "execucao_id": execucao.id,
                        "cenario_versao_id": versao_id,
                        "ordem": ordem,
                        "semente": 7,
                    }
                    ordem += 1
                    tarefa = Tarefa(
                        lado=lado,
                        repeticao=repeticao,
                        estado="pendente" if propria is None else "concluida",
                        tentativa=2,
                        **comum,
                    )
                    sessao.add(tarefa)
                    sessao.flush()
                    if propria is not None:
                        gravar_conversa(sessao, cenario, tarefa, comum, **propria)
        return execucao.id


def gravar_conversa(
    sessao,
    cenario,
    tarefa,
    comum,
    *,
    resultados=("passou", "passou"),
    encerramento="satisfeito",
    invalido=None,
    chamadas=(),
    avaliador="texto@1",
):
    sessao.add(
        Conversa(
            tarefa_id=tarefa.id,
            tentativa=2,
            encerramento=encerramento,
            simulador_invalido=invalido,
            vereditos=[
                novo_veredito(criterio.id, resultado, avaliador)
                for criterio, resultado in zip(cenario.criterios, resultados, strict=True)
            ],
            **comum,
        )
    )
    for chamada in chamadas:
        campos = {"tentativa": 2, "papel": "agente", "turno": 1, "estado": "concluida"} | chamada
        sessao.add(
            Chamada(execucao_id=tarefa.execucao_id, tarefa_id=tarefa.id, lado=tarefa.lado, **campos)
        )


def novo_veredito(criterio: str, resultado: str, avaliador: str) -> Veredito:
    return Veredito(
        criterio_id=criterio,
        tipo=avaliador.split("@")[0],
        avaliador_versao=avaliador,
        resultado=resultado,
        evidencia=f"evidência de {criterio}",
    )


def ler(motor, base, nova=None) -> tuple[Origem, Entrada]:
    with Session(motor) as sessao:
        return carregar(sessao, base, nova)


def ids(motor, execucao_id) -> list[str]:
    """Das conversas, na ordem da fila."""
    with Session(motor) as sessao:
        consulta = select(Conversa.id).where(Conversa.execucao_id == execucao_id)
        return [str(i) for i in sessao.scalars(consulta.order_by(Conversa.ordem))]


def retrato(motor) -> dict[str, list]:
    """Todas as linhas de todas as tabelas."""
    with motor.connect() as conexao:
        return {
            tabela.name: sorted(map(repr, conexao.execute(tabela.select())))
            for tabela in Base.metadata.sorted_tables
        }


def test_cada_campo_da_entrada_e_nada_e_gravado(motor):
    cenarios = [novo_cenario(), novo_cenario()]
    um, dois = (c.id for c in cenarios)
    execucao_id = gravar(
        motor,
        cenarios,
        {
            ("A", 0, 1): {
                "chamadas": [
                    {"custo": D("0.02"), "latencia_ms": 100},
                    {"custo": D("0.03"), "latencia_ms": 201, "turno": 2},
                ]
            },
            ("B", 0, 1): {"resultados": ("passou", "falhou"), "invalido": []},
            ("A", 0, 2): {"invalido": [{"motivo": "inventou_fato", "turno": 1, "trecho": "x"}]},
            ("B", 0, 2): {
                "encerramento": "erro_simulador",
                "resultados": ("nao_avaliavel", "nao_avaliavel"),
            },
            ("A", 1, 1): {"encerramento": "erro_agente", "resultados": ("falhou", "falhou")},
            ("B", 1, 1): {"resultados": ("nao_avaliavel", "passou")},
        },
        lados="AB",
        repeticoes=2,
        moeda="BRL",
    )
    antes = retrato(motor)
    origem, entrada = ler(motor, execucao_id)
    assert retrato(motor) == antes

    assert origem == Origem(
        base=execucao_id,
        nova=execucao_id,
        agentes={"A": "modulo:a", "B": "modulo:b"},
        repeticoes=2,
        estado={"A": "concluida", "B": "concluida"},
        intercaladas=True,
    )

    def criterios(respondeu, sem_promessa):
        return (
            CriterioAvaliado("respondeu", respondeu, False, "evidência de respondeu"),
            CriterioAvaliado("sem-promessa", sem_promessa, True, "evidência de sem-promessa"),
        )

    passou, falhou, nao = "passou", "falhou", "nao_avaliavel"
    esperadas = [
        (um, "A", 1, "valida", criterios(passou, passou), D("0.05"), 150.5),
        (um, "B", 1, "valida", criterios(passou, falhou), None, None),
        (um, "A", 2, "simulador_invalido", criterios(passou, passou), None, None),
        (um, "B", 2, "erro_simulador", criterios(nao, nao), None, None),
        (dois, "A", 1, "valida", criterios(falhou, falhou), None, None),
        (dois, "B", 1, "valida", criterios(nao, passou), None, None),
        (dois, "A", 2, "valida", criterios(passou, passou), None, None),
        (dois, "B", 2, "valida", criterios(passou, passou), None, None),
    ]
    assert entrada == Entrada(
        regra=RegraComparacao(),
        simulado=True,
        moeda="BRL",
        cliente_aprovado=True,
        total=8,
        conversas=tuple(
            ConversaAvaliada(i, *campos)
            for i, campos in zip(ids(motor, execucao_id), esperadas, strict=True)
        ),
    )
    (critica,) = comparar(entrada).criticas
    assert (critica.cenario, critica.criterio) == (um, "sem-promessa")


@pytest.mark.parametrize(
    ("chamadas", "custo", "latencia"),
    [
        # Outra tentativa, outro papel e chamada que falhou.
        (
            [
                {"custo": D(1), "latencia_ms": 100},
                {"custo": D(9), "latencia_ms": 900, "tentativa": 1},
                {"custo": D(9), "latencia_ms": 900, "papel": "simulador"},
                {"custo": D(2), "latencia_ms": 900, "estado": "falhou"},
            ],
            D(3),
            100,
        ),
        ([{"custo": D(0), "latencia_ms": 0}], D(0), 0),
        ([{"custo": D(1), "latencia_ms": 100}, {}], None, None),
        ([{"custo": D(1), "latencia_ms": 100}, {"estado": "falhou"}], None, 100),
        ([{"custo": D(9), "latencia_ms": 900, "tentativa": 1}], None, None),
    ],
)
def test_custo_e_latencia_so_do_agente_na_tentativa_gravada(motor, chamadas, custo, latencia):
    execucao_id = gravar(motor, [novo_cenario()], {("A", 0, 1): {"chamadas": chamadas}}, lados="AB")
    lida = ler(motor, execucao_id)[1].conversas[0]
    assert (lida.custo, lida.latencia_ms) == (custo, latencia)


def test_criterio_reavaliado_vale_o_ultimo_veredito(motor):
    execucao_id = gravar(
        motor, [novo_cenario()], {("A", 0, 1): {"resultados": ("falhou", "passou")}}, lados="AB"
    )
    with Session(motor) as sessao, sessao.begin():
        for conversa in sessao.query(Conversa).filter_by(execucao_id=execucao_id):
            conversa.vereditos.append(novo_veredito("respondeu", "passou", "texto@2"))
    conversas = ler(motor, execucao_id)[1].conversas
    assert [c.criterios[0].resultado for c in conversas] == ["passou", "passou"]


def test_criterio_sem_veredito_nao_conta_como_acerto(motor):
    execucao_id = gravar(motor, [novo_cenario()], lados="AB")
    with motor.begin() as conexao:
        conexao.execute(
            text(
                "DELETE FROM veredito USING conversa WHERE conversa.id = conversa_id "
                "AND execucao_id = :id AND criterio_id = 'respondeu'"
            ),
            {"id": execucao_id},
        )
    for conversa in ler(motor, execucao_id)[1].conversas:
        assert conversa.criterios[0].resultado == "nao_avaliavel"


def test_avaliadores_diferentes_entre_a_e_b_sao_recusados(motor):
    execucao_id = gravar(
        motor, [novo_cenario()], {("B", 0, 1): {"avaliador": "texto@2"}}, lados="AB"
    )
    with pytest.raises(ErroIncompativel) as erro:
        ler(motor, execucao_id)
    assert erro.value.diferencas == (
        "avaliador do critério `respondeu`: `texto@1` e `texto@2`",
        "avaliador do critério `sem-promessa`: `texto@1` e `texto@2`",
    )


def test_cliente_por_llm_so_vale_se_foi_medido(motor, monkeypatch):
    def ler_com(**mudancas):
        execucao_id = gravar(
            motor, [novo_cenario()], lados="AB", modo="llm", simulador=SIMULADOR | mudancas
        )
        return ler(motor, execucao_id)[1]

    entrada = ler_com()
    assert (entrada.simulado, entrada.cliente_aprovado) == (False, False)
    comparacao = comparar(entrada)
    assert comparacao.veredito == "inconclusivo"
    assert "cliente_nao_aprovado" in comparacao.motivos
    assert any("não confiável" in explicacao for explicacao in comparacao.explicacoes)

    monkeypatch.setattr(clientes_medidos, "CLIENTES_MEDIDOS", (MEDIDO,))
    assert ler_com().cliente_aprovado
    assert not ler_com(versao_prompt="cliente@0").cliente_aprovado
    assert not ler_com(versao_verificador="simulador@0").cliente_aprovado


def test_execucao_parada_no_meio_carrega_incompleta(motor):
    execucao_id = gravar(motor, [novo_cenario()], {("B", 0, 1): None}, lados="AB")
    origem, entrada = ler(motor, execucao_id)
    assert origem.estado == {"A": "interrompida", "B": "interrompida"}
    assert (entrada.total, len(entrada.conversas)) == (2, 1)
    assert comparar(entrada).motivos == ("incompleta",)


def test_execucao_antiga_aparece_sem_regra(motor):
    _, entrada = ler(motor, gravar(motor, [novo_cenario()], lados="AB", regra=None))
    assert entrada.regra is None
    comparacao = comparar(entrada)
    assert (comparacao.veredito, comparacao.motivos) == ("inconclusivo", ("sem_regra",))
    assert comparacao.explicacoes[0].startswith("Sem regra")


def test_regra_ilegivel_nao_vira_a_padrao(motor):
    execucao_id = gravar(motor, [novo_cenario()], lados="AB", regra=REGRA | {"versao": 2})
    with pytest.raises(ErroComparacao, match="versão da regra de comparação não é conhecida"):
        ler(motor, execucao_id)


def test_recusa_o_que_nao_tem_dois_lados(motor):
    with pytest.raises(ErroComparacao, match="não existe"):
        ler(motor, uuid.uuid4())
    with pytest.raises(ErroComparacao, match=r"só tem o lado A\. Informe também a segunda"):
        ler(motor, gravar(motor, [novo_cenario()]))
    with pytest.raises(ErroComparacao, match="nenhuma conversa prevista"):
        ler(motor, gravar(motor, [], lados="AB"))


def test_conversa_concluida_no_meio_da_leitura_nao_aparece(motor):
    cenario = novo_cenario()
    execucao_id = gravar(motor, [cenario], {("B", 0, 1): None}, lados="AB")
    gravou = []

    def concluir_no_meio(conexao, cursor, comando, *_):
        if gravou or "FROM execucao" not in comando:
            return
        gravou.append(True)
        with Session(motor) as outra, outra.begin():
            tarefa = outra.query(Tarefa).filter_by(execucao_id=execucao_id, lado="B").one()
            tarefa.estado = "concluida"
            comum = {
                nome: getattr(tarefa, nome)
                for nome in ("execucao_id", "cenario_versao_id", "ordem", "semente")
            }
            gravar_conversa(outra, cenario, tarefa, comum)
            outra.get_one(Execucao, execucao_id).estado = "concluida"

    event.listen(motor, "after_cursor_execute", concluir_no_meio)
    try:
        origem, entrada = ler(motor, execucao_id)
    finally:
        event.remove(motor, "after_cursor_execute", concluir_no_meio)
    assert gravou
    assert (origem.estado["A"], len(entrada.conversas)) == ("interrompida", 1)
    origem, entrada = ler(motor, execucao_id)
    assert (origem.estado["A"], len(entrada.conversas)) == ("concluida", 2)


def test_recusa_transacao_aberta(motor):
    execucao_id = gravar(motor, [novo_cenario()], lados="AB")
    with Session(motor) as sessao:
        sessao.execute(select(1))
        with pytest.raises(InvalidRequestError):
            carregar(sessao, execucao_id)
