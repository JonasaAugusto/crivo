"""Rotulagem às cegas. As linhas são inseridas direto, sem motor nem LLM."""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from crivo.banco.comparacao import carregar
from crivo.banco.modelos import (
    CenarioVersao,
    Conversa,
    LeituraSimulador,
    RodadaRotulo,
    RotuloHumano,
    Tarefa,
    Turno,
    Veredito,
)
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.banco.resumo import resumir
from crivo.banco.rotulagem import (
    ErroRotulagem,
    ItemCego,
    criar_rodada,
    gravar_rotulo,
    ler_item,
    listar_rodadas,
)
from crivo.cenarios import Cenario

FALAS = (("cliente", "Quero dois x-salada."), ("agente", "Qual é o endereço?"))
PERGUNTA = "O atendente respondeu ao que o cliente pediu?"


def montar(motor, conversas, *, estado="concluida", falas=FALAS) -> uuid.UUID:
    """Cada conversa é (lado, encerramento). Tudo o que a tela não pode ver diz "secreto"."""
    cenario = {
        "id": f"cenario-secreto-{uuid.uuid4().hex}",
        "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
        "objetivo": "Pedir dois x-salada.",
        "limite_turnos": 10,
        "criterios": [{"id": "criterio-secreto", "tipo": "texto", "nao_contem": "grátis"}],
    }
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, Cenario.model_validate(cenario)).id
        execucao = criar_execucao(
            sessao,
            lados={
                lado: DadosLado(f"agente_secreto:{lado}", modelo=f"modelo-secreto-{lado}")
                for lado in "AB"
            },
            rotulo="rotulo-secreto",
            semente=42,
        )
        execucao.modo, execucao.simulador, execucao.estado = "llm", {}, estado
        for ordem, (lado, encerramento) in enumerate(conversas):
            comum = {
                "execucao_id": execucao.id,
                "cenario_versao_id": versao,
                "ordem": ordem,
                "semente": 7,
                "tentativa": 1,
            }
            tarefa = Tarefa(lado=lado, repeticao=ordem + 1, estado="concluida", **comum)
            sessao.add(tarefa)
            sessao.flush()
            conversa = Conversa(
                tarefa_id=tarefa.id,
                encerramento=encerramento,
                erro="erro-secreto" if encerramento.startswith("erro") else None,
                estado_final={"estado-secreto": 1},
                simulador_invalido=[
                    {"motivo": "inventou_fato", "turno": 1, "trecho": "trecho-secreto"}
                ],
                turnos=[
                    Turno(
                        ordem=i,
                        papel=papel,
                        texto=texto,
                        chamadas=[{"nome": "ferramenta_secreta", "argumentos": {}}],
                    )
                    for i, (papel, texto) in enumerate(falas)
                ],
                vereditos=[
                    Veredito(
                        criterio_id="criterio-secreto",
                        tipo="texto",
                        avaliador_versao="texto@secreto",
                        resultado="falhou",
                        evidencia="evidencia-secreta",
                    )
                ],
                **comum,
            )
            sessao.add(conversa)
            sessao.flush()
            sessao.add(LeituraSimulador(conversa_id=conversa.id, invalido=False))
        return execucao.id


def varias(a: int, b: int) -> list[tuple[str, str]]:
    return [("A", "satisfeito")] * a + [("B", "satisfeito")] * b


def criar(motor, execucao_id, **campos) -> uuid.UUID:
    campos = {"criterio": "claro", "pergunta": PERGUNTA, "anotador": "autor"} | campos
    with Session(motor) as sessao, sessao.begin():
        return criar_rodada(sessao, execucao_id, **campos)


def gravar(motor, rodada, ordem, resultado="passou", observacao="") -> None:
    with Session(motor) as sessao, sessao.begin():
        gravar_rotulo(sessao, rodada, ordem, resultado, observacao)


def item(motor, rodada, ordem) -> ItemCego | None:
    with Session(motor) as sessao:
        return ler_item(sessao, rodada, ordem)


def escolha(motor, rodada) -> list[tuple[uuid.UUID, str]]:
    """As conversas da rodada, em ordem, com o lado de cada uma."""
    with Session(motor) as sessao:
        return [
            tuple(linha)
            for linha in sessao.execute(
                select(Conversa.id, Tarefa.lado)
                .join(RotuloHumano, RotuloHumano.conversa_id == Conversa.id)
                .join(Tarefa, Tarefa.id == Conversa.tarefa_id)
                .where(RotuloHumano.rodada_id == rodada)
                .order_by(RotuloHumano.ordem)
            )
        ]


def gravados(motor, rodada) -> list[RotuloHumano]:
    with Session(motor) as sessao:
        return list(
            sessao.scalars(
                select(RotuloHumano).filter_by(rodada_id=rodada).order_by(RotuloHumano.ordem)
            )
        )


def rodada_de(motor, id_):
    with Session(motor) as sessao:
        (achada,) = [r for r in listar_rodadas(sessao) if r.id == id_]
        return achada


@pytest.mark.parametrize(
    ("a", "b", "pedidas", "por_lado"),
    [
        (30, 30, 20, {"A": 10, "B": 10}),
        (30, 3, 20, {"A": 17, "B": 3}),
        (4, 2, 20, {"A": 4, "B": 2}),
        (5, 0, 3, {"A": 3}),
    ],
)
def test_escolha_equilibrada_e_embaralhada(motor, a, b, pedidas, por_lado):
    execucao_id = montar(motor, varias(a, b))
    rodada = criar(motor, execucao_id, quantidade=pedidas)
    escolhidas = escolha(motor, rodada)
    lados = [lado for _, lado in escolhidas]
    assert {lado: lados.count(lado) for lado in por_lado} == por_lado
    assert len(set(escolhidas)) == sum(por_lado.values()) == rodada_de(motor, rodada).total
    if a == b:
        assert lados not in (sorted(lados), sorted(lados, reverse=True))
        assert lados not in (["A", "B"] * 10, ["B", "A"] * 10)


def test_quantidade_impar_difere_em_uma_conversa(motor):
    rodada = criar(motor, montar(motor, varias(9, 9)), quantidade=7)
    lados = [lado for _, lado in escolha(motor, rodada)]
    assert abs(lados.count("A") - lados.count("B")) == 1


def test_outra_pessoa_recebe_as_mesmas_e_outro_criterio_muda_a_ordem(motor):
    execucao_id = montar(motor, varias(15, 15))
    um = criar(motor, execucao_id)
    gravar(motor, um, 1, "falhou")
    dois = criar(motor, execucao_id, anotador="segunda-pessoa")
    outro = criar(motor, execucao_id, criterio="respondeu-ao-pedido")
    assert escolha(motor, um) == escolha(motor, dois)
    assert escolha(motor, um) != escolha(motor, outro)
    assert item(motor, dois, 1).resultado is None  # nem a resposta da outra aparece


def test_a_escolha_nao_depende_dos_vereditos_e_fica_gravada(motor):
    execucao_id = montar(motor, varias(15, 15))
    um = criar(motor, execucao_id)
    antes = escolha(motor, um)
    with Session(motor) as sessao, sessao.begin():
        for conversa in sessao.scalars(select(Conversa).filter_by(execucao_id=execucao_id)):
            conversa.vereditos[0].resultado = "passou"
            conversa.simulador_invalido = []
    for ordem in (3, 1, 20):
        gravar(motor, um, ordem)
    assert escolha(motor, um) == antes
    assert escolha(motor, criar(motor, execucao_id, anotador="outra")) == antes


def test_erro_do_simulador_fica_fora_e_erro_do_agente_entra(motor):
    falas = FALAS[:1]
    execucao_id = montar(motor, [("A", "erro_simulador"), ("B", "erro_agente")], falas=falas)
    rodada = criar(motor, execucao_id)
    assert [lado for _, lado in escolha(motor, rodada)] == ["B"]
    lido = item(motor, rodada, 1)
    assert lido.falas == falas
    assert "secret" not in repr(lido) and "erro" not in repr(lido)


def test_item_nao_tem_como_revelar_versao_veredito_nem_marca(motor):
    assert {campo.name for campo in fields(ItemCego)} == {
        "rodada", "ordem", "total", "pergunta", "cliente", "descricao", "objetivo", "falas",
        "resultado", "observacao",
    }  # fmt: skip
    execucao_id = montar(motor, varias(10, 10))
    rodada = criar(motor, execucao_id)
    proibidos = {"secret", "satisfeito", "inventou_fato", "falhou", "'A'", "'B'", str(execucao_id)}
    proibidos |= {str(id_) for id_, _ in escolha(motor, rodada)}
    itens = [item(motor, rodada, ordem) for ordem in range(1, 21)]
    for lido in itens:
        assert not [valor for valor in proibidos if valor in repr(lido)]
    # A e B do mesmo cenário chegam iguais, a não ser pela posição.
    assert itens == [
        ItemCego(
            rodada=rodada,
            ordem=ordem,
            total=20,
            pergunta=PERGUNTA,
            cliente="Marina Exemplo",
            descricao="Direta.",
            objetivo="Pedir dois x-salada.",
            falas=FALAS,
            resultado=None,
            observacao=None,
        )
        for ordem in range(1, 21)
    ]


def test_ler_item_nao_consulta_veredito_nem_lado(motor):
    rodada = criar(motor, montar(motor, varias(1, 1)))
    with Session(motor) as sessao, sessao.begin():
        # Se a consulta tocasse nestas tabelas, esperaria a trava e estouraria o prazo.
        with Session(motor) as outra, outra.begin():
            outra.execute(text("LOCK veredito, tarefa, execucao_lado, leitura_simulador, chamada"))
            sessao.execute(text("SET LOCAL lock_timeout = '500ms'"))
            assert ler_item(sessao, rodada, 1).falas == FALAS


@pytest.mark.parametrize("ordem", [-1, 0, 3, 201, 10**30])
def test_ordem_fora_da_rodada(motor, ordem):
    rodada = criar(motor, montar(motor, varias(1, 1)))
    assert item(motor, rodada, ordem) is None
    with pytest.raises(ErroRotulagem, match="não tem a conversa"):
        gravar(motor, rodada, ordem)
    assert [r.resultado for r in gravados(motor, rodada)] == [None, None]


def test_rodada_que_nao_existe(motor):
    assert item(motor, uuid.uuid4(), 1) is None
    with pytest.raises(ErroRotulagem, match="não existe"):
        gravar(motor, uuid.uuid4(), 1)


@pytest.mark.parametrize(
    ("campos", "mensagem"),
    [
        ({"pergunta": " \n\x00"}, "Escreva a pergunta"),
        ({"pergunta": "a" * 501}, "até 500"),
        ({"criterio": ""}, "O critério deve"),
        ({"criterio": "Não vale"}, "O critério deve"),
        ({"criterio": "claro\n"}, "O critério deve"),
        ({"criterio": "a" * 41}, "O critério deve"),
        ({"anotador": "Ana Exemplo"}, "O apelido"),
        ({"anotador": "ana@exemplo.com"}, "O apelido"),
        ({"anotador": "529982247-25"}, "O apelido"),
        ({"quantidade": 0}, "de 1 a 200"),
        ({"quantidade": 201}, "de 1 a 200"),
    ],
)
def test_rodada_recusada_nao_grava_nada(motor, campos, mensagem):
    execucao_id = montar(motor, varias(1, 1))
    with pytest.raises(ErroRotulagem, match=mensagem):
        criar(motor, execucao_id, **campos)
    with Session(motor) as sessao:
        assert not sessao.scalars(select(RodadaRotulo).filter_by(execucao_id=execucao_id)).all()


@pytest.mark.parametrize("estado", ["rodando", "interrompida", "pausada_por_teto", "falhou"])
def test_so_execucao_completa_entra(motor, estado):
    with pytest.raises(ErroRotulagem, match="não está completa"):
        criar(motor, montar(motor, varias(1, 1), estado=estado))


def test_execucao_sem_o_que_rotular(motor):
    with pytest.raises(ErroRotulagem, match="não existe"):
        criar(motor, uuid.uuid4())
    with pytest.raises(ErroRotulagem, match="não tem conversa"):
        criar(motor, montar(motor, [("A", "erro_simulador")]))
    with pytest.raises(ErroRotulagem, match="não tem conversa"):
        criar(motor, montar(motor, varias(1, 0), falas=()))


def test_rodada_repetida_e_recusada_e_preserva_a_primeira(motor):
    execucao_id = montar(motor, varias(2, 2))
    rodada = criar(motor, execucao_id)
    gravar(motor, rodada, 1, "falhou")
    with pytest.raises(ErroRotulagem, match="já tem uma rodada"):
        criar(motor, execucao_id, pergunta="Outra?", quantidade=1)
    achada = rodada_de(motor, rodada)
    assert (achada.pergunta, achada.feitos, achada.total) == (PERGUNTA, 1, 4)


def test_duas_criacoes_ao_mesmo_tempo_dao_uma_rodada(motor):
    execucao_id = montar(motor, varias(5, 5))
    largada = threading.Barrier(4, timeout=20)

    def tentar(_):
        largada.wait()
        try:
            return criar(motor, execucao_id)
        except ErroRotulagem as erro:
            return str(erro)

    with ThreadPoolExecutor(4) as fila:
        respostas = list(fila.map(tentar, range(4)))
    (rodada,) = [r for r in respostas if isinstance(r, uuid.UUID)]
    assert all("já tem uma rodada" in r for r in respostas if r != rodada)
    assert len(gravados(motor, rodada)) == 10


def test_responder_parar_continuar_e_trocar(motor):
    execucao_id = montar(motor, varias(2, 1))
    rodada = criar(motor, execucao_id)
    inicio = rodada_de(motor, rodada)
    assert (inicio.criterio, inicio.pergunta, inicio.anotador) == ("claro", PERGUNTA, "autor")
    assert (inicio.feitos, inicio.total, inicio.proxima) == (0, 3, 1)

    gravar(motor, rodada, 1, "passou", " boa ")
    gravar(motor, rodada, 3, "nao_avaliavel")
    meio = rodada_de(motor, rodada)
    assert (meio.feitos, meio.proxima) == (2, 2)
    antes = gravados(motor, rodada)
    assert item(motor, rodada, 1).observacao == "boa"

    gravar(motor, rodada, 1, "falhou")
    depois = gravados(motor, rodada)
    assert (item(motor, rodada, 1).resultado, item(motor, rodada, 1).observacao) == ("falhou", None)
    assert depois[0].rotulado_em > antes[0].rotulado_em
    assert [r.rotulado_em for r in depois[1:]] == [None, antes[2].rotulado_em]

    gravar(motor, rodada, 2)
    fim = rodada_de(motor, rodada)
    assert (fim.feitos, fim.proxima) == (3, None)


def test_dois_rotulos_ao_mesmo_tempo_vale_o_ultimo_inteiro(motor):
    rodada = criar(motor, montar(motor, varias(2, 0)))
    pares = [("passou", "um"), ("falhou", "dois")]
    with ThreadPoolExecutor(1) as fila, Session(motor) as primeira:
        gravar_rotulo(primeira, rodada, 1, *pares[0])
        segunda = fila.submit(gravar, motor, rodada, 1, *pares[1])
        gravar(motor, rodada, 2)  # outra conversa não espera
        with pytest.raises(TimeoutError):
            segunda.result(0.5)
        primeira.commit()
        segunda.result(20)
    um, dois = gravados(motor, rodada)
    assert (um.resultado, um.observacao) == pares[1]
    assert dois.resultado == "passou"
    assert um.rotulado_em > dois.rotulado_em


def test_observacao_e_mascarada_limpa_e_limitada(motor):
    rodada = criar(motor, montar(motor, varias(1, 0)))
    for escrita, gravada in {
        "disse ana@exemplo.com": "disse [E-MAIL]",
        "disse ana\x00@exem\u202eplo.com": "disse [E-MAIL]",
        "um\r\ndois\x1b": "um\ndois",
        " \r\n ": None,
        "é" * 1000: "é" * 1000,
    }.items():
        gravar(motor, rodada, 1, "passou", escrita)
        assert item(motor, rodada, 1).observacao == gravada
    with pytest.raises(ErroRotulagem, match="até 1000"):
        gravar(motor, rodada, 1, "falhou", "é" * 1001)
    assert item(motor, rodada, 1).resultado == "passou"


@pytest.mark.parametrize("resultado", ["", "bom", "PASSOU", "None"])
def test_resultado_desconhecido_e_recusado(motor, resultado):
    rodada = criar(motor, montar(motor, varias(1, 0)))
    with pytest.raises(ErroRotulagem, match="três respostas"):
        gravar(motor, rodada, 1, resultado)
    assert gravados(motor, rodada)[0].resultado is None


def test_pergunta_e_mascarada(motor):
    rodada = criar(motor, montar(motor, varias(1, 0)), pergunta="Citou ana@exemplo.com?\x00")
    assert item(motor, rodada, 1).pergunta == "Citou [E-MAIL]?"


def test_nenhuma_funcao_confirma_a_transacao(motor):
    execucao_id = montar(motor, varias(1, 0))
    with Session(motor) as sessao:
        rodada = criar_rodada(
            sessao, execucao_id, criterio="claro", pergunta=PERGUNTA, anotador="autor"
        )
        gravar_rotulo(sessao, rodada, 1, "passou", "")
        sessao.rollback()
    assert item(motor, rodada, 1) is None


def test_do_rotulo_se_chega_ao_cenario_ao_criterio_e_a_quem_respondeu(motor):
    execucao_id = montar(motor, varias(1, 1))
    rodada = criar(motor, execucao_id)
    gravar(motor, rodada, 1)
    with Session(motor) as sessao:
        linha = sessao.execute(
            select(CenarioVersao.numero, CenarioVersao.hash, RodadaRotulo)
            .join(Conversa, Conversa.cenario_versao_id == CenarioVersao.id)
            .join(RotuloHumano, RotuloHumano.conversa_id == Conversa.id)
            .join(RodadaRotulo, RodadaRotulo.id == RotuloHumano.rodada_id)
            .where(RodadaRotulo.id == rodada, RotuloHumano.resultado.is_not(None))
        ).one()
        assert linha.numero == 1 and linha.hash
        gravada = linha.RodadaRotulo
        assert (gravada.criterio, gravada.pergunta, gravada.anotador) == (
            "claro", PERGUNTA, "autor",
        )  # fmt: skip


def test_rotulo_nao_muda_veredito_leitura_resumo_nem_comparacao(motor):
    execucao_id = montar(motor, varias(3, 3))

    def retrato():
        with Session(motor) as sessao:
            comparacao = carregar(sessao, execucao_id)
        with Session(motor) as sessao:
            conversas = select(Conversa.id).filter_by(execucao_id=execucao_id)
            return (
                comparacao,
                resumir(sessao, execucao_id),
                [
                    tuple(linha)
                    for tabela in (Veredito, LeituraSimulador)
                    for linha in sessao.execute(
                        select(tabela.__table__)
                        .where(tabela.conversa_id.in_(conversas))
                        .order_by(tabela.id)
                    )
                ],
            )

    antes = retrato()
    assert len(antes[2]) == 12
    rodada = criar(motor, execucao_id)
    for ordem in range(1, 7):
        gravar(motor, rodada, ordem, "passou", "contra o veredito")
    assert retrato() == antes
