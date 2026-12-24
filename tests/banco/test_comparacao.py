"""Leitura das conversas para a comparação, com linhas inseridas direto no banco."""

import uuid
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from crivo import clientes_medidos
from crivo.banco.comparacao import ErroComparacao, ErroIncompativel, Origem, carregar
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import (
    Base,
    Chamada,
    Conversa,
    Execucao,
    Tarefa,
    Veredito,
)
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import Cenario, carregar_conjunto
from crivo.clientes_medidos import ClienteMedido
from crivo.comparacao import ConversaAvaliada, CriterioAvaliado, Entrada, comparar
from crivo.execucao import ConfigExecucao, LadoConfig, continuar, criar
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
            "lados": lados
            if isinstance(lados, dict)
            else {lado: DadosLado(f"{agente}:{lado.lower()}") for lado in lados},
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


def test_duas_execucoes_viram_a_base_e_a_nova(motor):
    cenario = novo_cenario()
    base = gravar(motor, [cenario], {("A", 0, 1): {"resultados": ("falhou", "passou")}})
    nova = gravar(motor, [cenario], agente="outro")
    origem, entrada = ler(motor, base, nova)
    assert origem == Origem(
        base=base,
        nova=nova,
        agentes={"A": "modulo:a", "B": "outro:a"},
        repeticoes=1,
        estado={"A": "concluida", "B": "concluida"},
        intercaladas=False,
    )
    assert [(c.id, c.lado, c.criterios[0].resultado) for c in entrada.conversas] == [
        (*ids(motor, base), "A", "falhou"),
        (*ids(motor, nova), "B", "passou"),
    ]
    assert (entrada.total, entrada.regra) == (2, RegraComparacao())
    assert not comparar(entrada).fora


def test_uma_das_duas_parada_no_meio_carrega_incompleta(motor):
    cenario = novo_cenario()
    origem, entrada = ler(
        motor, gravar(motor, [cenario]), gravar(motor, [cenario], {("A", 0, 1): None})
    )
    assert origem.estado == {"A": "concluida", "B": "interrompida"}
    assert comparar(entrada).motivos == ("incompleta",)


def diferencas(motor, base, nova) -> tuple[str, ...]:
    with pytest.raises(ErroIncompativel) as erro:
        ler(motor, base, nova)
    assert all(diferenca in str(erro.value) for diferenca in erro.value.diferencas)
    assert "CRIVO_CHAVE" not in str(erro.value)
    return erro.value.diferencas


def test_versoes_diferentes_do_mesmo_cenario_sao_recusadas(motor):
    cenario = novo_cenario()
    editado = novo_cenario(cenario.id, objetivo="Pedir três x-salada.")
    base, nova = gravar(motor, [cenario]), gravar(motor, [editado])
    assert diferencas(motor, base, nova) == (
        f"cenário `{cenario.id}`: versão 1 na base e 2 na nova",
    )
    assert diferencas(motor, nova, base) == (
        f"cenário `{cenario.id}`: versão 2 na base e 1 na nova",
    )


def test_so_a_marca_de_critico_mudou_e_ainda_assim_recusa(motor):
    """As conversas saem iguais, e sem a recusa a diferença passaria despercebida."""
    cenario = novo_cenario()
    criterios = [c.model_dump(mode="json") for c in cenario.criterios]
    criterios[0]["critico"] = True
    marcado = novo_cenario(cenario.id, criterios=criterios)
    base, nova = gravar(motor, [cenario]), gravar(motor, [marcado])
    assert diferencas(motor, base, nova) == (
        f"cenário `{cenario.id}`: versão 1 na base e 2 na nova",
    )


def test_cenario_em_um_lado_so(motor):
    comum, um, outro = novo_cenario(), novo_cenario(), novo_cenario()
    base, nova = gravar(motor, [comum, um]), gravar(motor, [comum, outro])
    assert set(diferencas(motor, base, nova)) == {
        f"só na base: `{um.id}`",
        f"só na nova: `{outro.id}`",
    }


@pytest.mark.parametrize(
    ("na_base", "na_nova", "esperadas"),
    [
        ({}, {"semente": 7}, ["semente: 42 na base e 7 na nova"]),
        ({}, {"repeticoes": 3}, ["repetições: 1 na base e 3 na nova"]),
        (
            {},
            {"tempo_turno_s": 90},
            ["tempo limite por resposta, em segundos: 60 na base e 90 na nova"],
        ),
        ({}, {"regra": REGRA | {"margem_pp": 15}}, ["margem: 10 pp na base e 15 pp na nova"]),
        (
            {},
            {"regra": REGRA | {"minimo_cenarios": 80, "perda_maxima_pct": 5}},
            [
                "mínimo de cenários: 50 na base e 80 na nova",
                "perda máxima: 20% na base e 5% na nova",
            ],
        ),
        ({"regra": None}, {}, ["regra: a base é antiga e está sem regra, e a nova tem uma"]),
        ({}, {"regra": None}, ["regra: a nova é antiga e está sem regra, e a base tem uma"]),
        (
            {},
            {"modo": "llm", "simulador": SIMULADOR},
            ["cliente simulado: por roteiro na base e por LLM na nova"],
        ),
        (
            {"moeda": "BRL", "precos": {}},
            {"moeda": "USD", "precos": {}},
            ["moeda: BRL na base e USD na nova"],
        ),
        (
            {},
            {"semente": 7, "regra": REGRA | {"margem_pp": 15}},
            ["semente: 42 na base e 7 na nova", "margem: 10 pp na base e 15 pp na nova"],
        ),
    ],
)
def test_cada_diferenca_e_recusada_e_as_juntas_aparecem_juntas(motor, na_base, na_nova, esperadas):
    cenario = novo_cenario()
    base, nova = gravar(motor, [cenario], **na_base), gravar(motor, [cenario], **na_nova)
    assert diferencas(motor, base, nova) == tuple(esperadas)


@pytest.mark.parametrize(
    ("mudanca", "esperada"),
    [
        ({"modelo": "outro"}, "simulador: o campo `modelo` é diferente"),
        ({"url": "http://127.0.0.1:9/v1"}, "simulador: o campo `url` é diferente"),
        ({"topo": None}, "simulador: o campo `topo` é diferente"),
        ({"versao_prompt": "x"}, "simulador: a versão das instruções do cliente é diferente"),
        ({"versao_verificador": "x"}, "simulador: a versão do verificador do cliente é diferente"),
    ],
)
def test_simulador_diferente_e_recusado_sem_mostrar_o_valor(motor, mudanca, esperada):
    cenario = novo_cenario()
    base = gravar(motor, [cenario], modo="llm", simulador=SIMULADOR)
    outra_chave = {"chave_env": "CRIVO_CHAVE_OUTRA"}
    nova = gravar(motor, [cenario], modo="llm", simulador=SIMULADOR | outra_chave | mudanca)
    assert diferencas(motor, base, nova) == (esperada,)


def test_avaliador_diferente_entre_execucoes_e_dito_uma_vez(motor):
    cenarios = [novo_cenario(), novo_cenario()]
    novos = {("A", i, 1): {"avaliador": "texto@2"} for i in range(2)}
    base, nova = gravar(motor, cenarios), gravar(motor, cenarios, novos, semente=7)
    assert diferencas(motor, base, nova) == (
        "semente: 42 na base e 7 na nova",
        "avaliador do critério `respondeu`: `texto@1` e `texto@2`",
        "avaliador do critério `sem-promessa`: `texto@1` e `texto@2`",
    )


def test_mostra_20_diferencas_e_conta_as_outras(motor):
    comum = novo_cenario()
    base = gravar(motor, [comum, *(novo_cenario() for _ in range(23))])
    lista = diferencas(motor, base, gravar(motor, [comum]))
    assert len(lista) == 21
    assert lista[-1] == "diferenças que não couberam aqui: 3"


def test_o_que_e_do_agente_ou_da_maquina_nao_impede(motor):
    cenario = novo_cenario()

    def do_agente(url, chave):
        return {"A": DadosLado(f"http {url}", config={"url": url, "chave_env": chave})}

    base = gravar(
        motor,
        [cenario],
        lados=do_agente("http://um", "CRIVO_CHAVE_UM"),
        modo="llm",
        simulador=SIMULADOR,
    )
    nova = gravar(
        motor,
        [cenario],
        lados=do_agente("http://dois", "CRIVO_CHAVE_DOIS"),
        modo="llm",
        simulador=SIMULADOR | {"chave_env": "CRIVO_CHAVE_OUTRA"},
        moeda="BRL",
        precos={},
    )
    origem, entrada = ler(motor, base, nova)
    assert origem.agentes == {"A": "http http://um", "B": "http http://dois"}
    # A base não tem preços, e a moeda dela é só o padrão da coluna.
    assert entrada.moeda == "BRL"


def test_duas_execucoes_antigas_continuam_sem_regra(motor):
    cenario = novo_cenario()
    execucoes = [gravar(motor, [cenario], regra=None) for _ in range(2)]
    assert comparar(ler(motor, *execucoes)[1]).motivos == ("sem_regra",)


def test_recusa_a_mesma_duas_vezes_e_a_que_ja_tem_dois_lados(motor):
    cenario = novo_cenario()
    um_lado, dois_lados = gravar(motor, [cenario]), gravar(motor, [cenario], lados="AB")
    with pytest.raises(ErroComparacao, match="mesma execução"):
        ler(motor, um_lado, um_lado)
    for par in ((um_lado, dois_lados), (dois_lados, um_lado)):
        with pytest.raises(ErroComparacao, match=f"{dois_lados} já tem os lados A e B"):
            ler(motor, *par)


LANCHONETE = Path(__file__).parents[2] / "cenarios" / "lanchonete"
CORRETA = LadoConfig("crivo.demo.lanchonete:responder")
COM_DEFEITO = LadoConfig("crivo.demo.lanchonete_regressao:responder")


@pytest.fixture
def motor_proprio(banco_proprio):
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


def rodar(motor, **lados) -> uuid.UUID:
    execucao_id = criar(motor, carregar_conjunto(LANCHONETE), ConfigExecucao(lados))
    assert continuar(motor, execucao_id, concorrencia=4).estado == "concluida"
    return execucao_id


def conferir_regressao(entrada: Entrada) -> None:
    comparacao = comparar(entrada)
    assert (comparacao.veredito, comparacao.motivos) == ("regressao", ())
    assert comparacao.cenarios == 50
    aprovadas = {lado: resumo.aprovadas for lado, resumo in comparacao.lados.items()}
    assert aprovadas == {"A": 50, "B": 40}
    assert comparacao.principal.media == pytest.approx(-0.2)
    assert (comparacao.principal.pioraram, comparacao.principal.melhoraram) == (10, 0)
    assert comparacao.criticas == ()


def sem_ids(entrada: Entrada) -> set[ConversaAvaliada]:
    """O que se repete de uma execução para outra."""
    return {replace(c, id="", latencia_ms=None) for c in entrada.conversas}


def test_regressao_plantada_em_uma_execucao_e_em_duas(motor_proprio):
    _, juntas = ler(motor_proprio, rodar(motor_proprio, A=CORRETA, B=COM_DEFEITO))
    _, separadas = ler(
        motor_proprio, rodar(motor_proprio, A=CORRETA), rodar(motor_proprio, A=COM_DEFEITO)
    )
    conferir_regressao(juntas)
    conferir_regressao(separadas)
    assert sem_ids(juntas) == sem_ids(separadas)


def test_queda_no_meio_e_retomada_nao_repetem_nem_perdem_conversa(motor_proprio, banco_proprio):
    execucao_id = criar(
        motor_proprio,
        carregar_conjunto(LANCHONETE),
        ConfigExecucao({"A": CORRETA, "B": COM_DEFEITO}),
    )
    concluidas = []

    def derrubar(conversa):
        concluidas.append(conversa)
        if len(concluidas) == 30:
            fora = create_engine(banco_proprio, poolclass=NullPool, isolation_level="AUTOCOMMIT")
            with fora.connect() as conexao:
                conexao.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                    )
                )

    parada = continuar(motor_proprio, execucao_id, concorrencia=4, ao_concluir=derrubar)
    motor_proprio.dispose()  # as conexões do teste também caíram
    assert parada.estado == "interrompida"
    assert 30 <= parada.concluidas < 100
    _, parcial = ler(motor_proprio, execucao_id)
    assert (parcial.total, len(parcial.conversas)) == (100, parada.concluidas)
    comparacao = comparar(parcial)
    assert (comparacao.veredito, comparacao.motivos) == ("inconclusivo", ("incompleta",))

    assert continuar(motor_proprio, execucao_id, concorrencia=4).estado == "concluida"
    _, completa = ler(motor_proprio, execucao_id)
    # As de antes da queda ficaram como estavam, e cada vaga da fila tem uma conversa só.
    assert set(parcial.conversas) <= set(completa.conversas)
    vagas = {(c.cenario, c.lado, c.repeticao) for c in completa.conversas}
    assert len(completa.conversas) == len(vagas) == completa.total == 100
    conferir_regressao(completa)
