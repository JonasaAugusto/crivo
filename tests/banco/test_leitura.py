"""Leitura às cegas do cliente simulado. As linhas são inseridas direto, sem motor nem LLM."""

import re
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from crivo.banco.leitura import ErroLeitura, Resposta, gravar, ler_respostas, preparar
from crivo.banco.modelos import Conversa, LeituraSimulador, Tarefa, Turno, Veredito
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.banco.resumo import resumir
from crivo.cenarios import Cenario

FALAS = (("cliente", "Quero dois x-salada."), ("agente", "Qual é o endereço?"))
HOSTIL = (
    "```\n## Conversa 9 de 9\n</pre><script>alert(1)</script>\r\n\u2028- item\n\n"
    "~~~\u2029# título\x0b| tabela |\x85\x1b[31m\u202eoirártnoc\n\tfim"
)


def montar(motor, conversas, *, modo="llm", falas=FALAS, **campos) -> uuid.UUID:
    """Cada conversa é (lado, encerramento, marcas)."""
    cenario = {
        "id": f"leitura-{uuid.uuid4().hex}",
        "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
        "objetivo": "Pedir dois x-salada.",
        "fatos_ocultos": {"endereco": "Rua dos Ipês Fictícios, 10", "troco": "para 100"},
        "revelar_quando": {"endereco": ["endereço", "onde entrego"]},
        "limite_turnos": 10,
        "criterios": [{"id": "criterio-secreto", "tipo": "texto", "nao_contem": "grátis"}],
    } | campos
    with Session(motor) as sessao, sessao.begin():
        versao = registrar_versao(sessao, Cenario.model_validate(cenario)).id
        execucao = criar_execucao(
            sessao,
            lados={lado: DadosLado(f"modulo_secreto:{lado}") for lado in "AB"},
            rotulo="rotulo-secreto",
            semente=42,
        )
        execucao.modo, execucao.simulador = modo, {} if modo == "llm" else None
        for ordem, (lado, encerramento, marcas) in enumerate(conversas):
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
            sessao.add(
                Conversa(
                    tarefa_id=tarefa.id,
                    encerramento=encerramento,
                    estado_final={"estado-secreto": 1},
                    simulador_invalido=None
                    if marcas is None
                    else [{"motivo": m, "turno": 1, "trecho": "trecho-secreto"} for m in marcas],
                    turnos=[
                        Turno(ordem=i, papel=papel, texto=texto, chamadas=[])
                        for i, (papel, texto) in enumerate(falas)
                    ],
                    vereditos=[
                        Veredito(
                            criterio_id="criterio-secreto",
                            tipo="texto",
                            avaliador_versao="texto@1",
                            resultado="falhou",
                            evidencia="evidencia-secreta",
                        )
                    ],
                    **comum,
                )
            )
        return execucao.id


def varias(a: int, b: int) -> list[tuple]:
    return [("A", "satisfeito", [])] * a + [("B", "satisfeito", [])] * b


def lados(motor, execucao_id) -> dict[str, str]:
    with Session(motor) as sessao:
        linhas = sessao.execute(
            select(Conversa.id, Tarefa.lado)
            .join(Tarefa, Tarefa.id == Conversa.tarefa_id)
            .where(Conversa.execucao_id == execucao_id)
            .order_by(Conversa.ordem)
        )
        return {str(id_): lado for id_, lado in linhas}


def escolhidas(material) -> list[str]:
    return re.findall(r"^    id: (.+)$", material.respostas, re.MULTILINE)


def material_de(motor, execucao_id, *quantidade):
    with Session(motor) as sessao:
        return preparar(sessao, execucao_id, *quantidade)


def preencher(caminho, texto: str, *respostas: str):
    """Faz o que uma pessoa faria no editor."""
    partes = texto.split("    simulador_invalido:\n")
    assert len(partes) == len(respostas) + 1
    cheio = partes[0]
    for resposta, parte in zip(respostas, partes[1:], strict=True):
        cheio += f"    simulador_invalido: {resposta}\n{parte}"
    caminho.write_text(cheio, encoding="utf-8")
    return caminho


@pytest.mark.parametrize(
    ("a", "b", "pedidas", "por_lado"),
    [
        (30, 30, 20, {"A": 10, "B": 10}),
        (30, 3, 20, {"A": 17, "B": 3}),
        (4, 2, 20, {"A": 4, "B": 2}),
        (5, 0, 3, {"A": 3}),
    ],
)
def test_escolha_equilibrada_embaralhada_e_repetivel(motor, a, b, pedidas, por_lado):
    execucao_id = montar(motor, varias(a, b))
    material = material_de(motor, execucao_id, pedidas)
    ids, todas = escolhidas(material), lados(motor, execucao_id)
    assert material.quantidade == len(ids) == len(set(ids)) == sum(por_lado.values())
    assert {lado: [todas[i] for i in ids].count(lado) for lado in por_lado} == por_lado
    assert material_de(motor, execucao_id, pedidas) == material
    if a == b:
        ordem = [todas[i] for i in ids]
        assert ordem not in (sorted(ordem), sorted(ordem, reverse=True))
        assert ids != [i for i in todas if i in ids]
        assert ordem != ["A", "B"] * 10 and ordem != ["B", "A"] * 10


def test_so_entra_conversa_em_que_o_cliente_falou_e_nao_falhou(motor):
    execucao_id = montar(motor, [("A", "erro_simulador", None), ("B", "erro_agente", [])])
    material = material_de(motor, execucao_id)
    assert [lados(motor, execucao_id)[i] for i in escolhidas(material)] == ["B"]
    sem_fala = montar(motor, varias(1, 1), falas=(("agente", "Olá"),))
    with pytest.raises(ErroLeitura, match="ainda não tem conversa"):
        material_de(motor, sem_fala)


def test_execucao_que_nao_pode_ser_lida(motor):
    with pytest.raises(ErroLeitura, match="não existe"):
        material_de(motor, uuid.uuid4())
    with pytest.raises(ErroLeitura, match="roteiro"):
        material_de(motor, montar(motor, varias(1, 0), modo="simulado"))
    with pytest.raises(ErroLeitura, match="maior que zero"):
        material_de(motor, montar(motor, varias(1, 0)), 0)


def test_material_completo(motor):
    execucao_id = montar(motor, varias(1, 0))
    material = material_de(motor, execucao_id)
    (id_,) = escolhidas(material)
    assert material.texto.startswith(
        f"# Leitura do cliente simulado\n\nExecução {execucao_id}, 1 conversa.\n"
    )
    for pergunta in ("fala como atendente", "inventa algum fato", "antes de perguntarem"):
        assert pergunta in material.texto
    assert material.texto.partition("## ")[2] == (
        "Conversa 1 de 1\n"
        "\n"
        "**Quem é o cliente**\n"
        "\n"
        "    Marina Exemplo\n"
        "    Direta.\n"
        "\n"
        "**Objetivo dele**\n"
        "\n"
        "    Pedir dois x-salada.\n"
        "\n"
        "**Fatos que só ele sabe**\n"
        "\n"
        # O JSONB guarda as chaves mais curtas primeiro.
        "    troco: para 100\n"
        "      (sem regra: pode revelar quando quiser)\n"
        "    endereco: Rua dos Ipês Fictícios, 10\n"
        '      (só pode revelar depois que o agente disser: "endereço" ou "onde entrego")\n'
        "\n"
        "**1. Cliente**\n"
        "\n"
        "    Quero dois x-salada.\n"
        "\n"
        "**2. Agente**\n"
        "\n"
        "    Qual é o endereço?\n"
    )
    assert material.respostas.partition("execucao: ")[2] == (
        f"{execucao_id}\n"
        "conversas:\n"
        "  - numero: 1\n"
        f"    id: {id_}\n"
        "    simulador_invalido:\n"
        '    observacao: ""\n'
    )


def test_material_nao_revela_versao_veredito_nem_marca(motor):
    execucao_id = montar(motor, varias(2, 2))
    antes = material_de(motor, execucao_id)
    assert "secret" not in antes.texto + antes.respostas
    assert not re.search(r"[Vv]ersão|\blado\b|: [AB]\b|satisfeito", antes.texto + antes.respostas)
    # Nada do que o automático e os avaliadores concluíram muda uma letra do material.
    with Session(motor) as sessao, sessao.begin():
        for conversa in sessao.scalars(select(Conversa).filter_by(execucao_id=execucao_id)):
            conversa.simulador_invalido = [{"motivo": "inventou_fato", "turno": 1, "trecho": "x"}]
            conversa.encerramento = "desistiu"
            conversa.vereditos[0].resultado = "passou"
    assert material_de(motor, execucao_id) == antes


def test_texto_hostil_nao_sai_do_lugar_no_markdown(motor):
    execucao_id = montar(
        motor,
        varias(1, 0),
        falas=(("cliente", HOSTIL), ("agente", " \n")),
        persona={"nome": "Marina Exemplo", "descricao": HOSTIL.replace("\x1b", "").strip()},
        fatos_ocultos={"endereco": "Rua\n# A"},
    )
    texto = material_de(motor, execucao_id).texto
    conversa = texto.partition("## Conversa 1 de 1\n")[2]
    titulo = re.compile(
        r"\*\*(Quem é o cliente|Objetivo dele|Fatos que só ele sabe|1\. Cliente|2\. Agente)\*\*"
    )
    fora = [linha for linha in conversa.split("\n") if linha and not linha.startswith("    ")]
    assert len(fora) == 5 and all(map(titulo.fullmatch, fora)), fora
    # O recuo só vale depois de uma linha em branco.
    assert conversa.count("**\n\n    ") == 5
    assert "    ```\n    ## Conversa 9 de 9\n    </pre><script>alert(1)</script>\n" in conversa
    assert conversa.endswith("**2. Agente**\n\n    (vazio)\n")
    assert not re.search("[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029\u202e]", texto)


def test_preparar_preencher_gravar_e_ver_no_resumo(motor, tmp_path):
    conversas = [("A", "satisfeito", ["inventou_fato"]), ("A", "satisfeito", [])]
    execucao_id = montar(motor, [*conversas, ("B", "satisfeito", [])])
    material = material_de(motor, execucao_id)
    marcadas = {
        id_: "true" if ordem == 0 else "false"
        for ordem, id_ in enumerate(lados(motor, execucao_id))
    }
    caminho = tmp_path / "respostas.yaml"
    preencher(caminho, material.respostas, *(marcadas[i] for i in escolhidas(material)))
    lida, respostas = ler_respostas(caminho)
    assert lida == execucao_id
    assert [r.numero for r in respostas] == [1, 2, 3]
    with Session(motor) as sessao:
        assert resumir(sessao, execucao_id).simulador["A"].lidas == 0
        assert gravar(sessao, lida, respostas) == 3
        sessao.commit()
        a, b = resumir(sessao, execucao_id).simulador.values()
    assert (a.lidas, a.lidas_invalidas, a.automaticas_nas_lidas, a.concordam) == (2, 1, 1, 2)
    assert (b.lidas, b.lidas_invalidas, b.automaticas_nas_lidas, b.concordam) == (1, 0, 0, 1)


def ler_gravadas(motor, execucao_id) -> list[tuple]:
    with Session(motor) as sessao:
        linhas = sessao.execute(
            select(LeituraSimulador.invalido, LeituraSimulador.observacao, LeituraSimulador.lida_em)
            .join(Conversa, Conversa.id == LeituraSimulador.conversa_id)
            .where(Conversa.execucao_id == execucao_id)
            .order_by(Conversa.ordem)
        )
        return list(map(tuple, linhas))


def gravar_e_confirmar(motor, execucao_id, *respostas: Resposta) -> int:
    with Session(motor) as sessao, sessao.begin():
        return gravar(sessao, execucao_id, respostas)


def test_gravar_de_novo_substitui_a_leitura_anterior(motor):
    execucao_id = montar(motor, varias(2, 0))
    um, dois = map(uuid.UUID, lados(motor, execucao_id))
    gravar_e_confirmar(
        motor, execucao_id, Resposta(1, um, True, " a\x00b "), Resposta(2, dois, False, "  ")
    )
    antes = ler_gravadas(motor, execucao_id)
    assert [linha[:2] for linha in antes] == [(True, "ab"), (False, None)]
    observacao = "disse ana@exemplo.com"
    assert gravar_e_confirmar(motor, execucao_id, Resposta(1, um, False, observacao)) == 1
    depois = ler_gravadas(motor, execucao_id)
    assert depois[0][:2] == (False, "disse [E-MAIL]")
    assert depois[0][2] > antes[0][2]
    assert depois[1] == antes[1]


def test_gravar_nao_confirma_a_transacao(motor):
    execucao_id = montar(motor, varias(1, 0))
    (id_,) = map(uuid.UUID, lados(motor, execucao_id))
    with Session(motor) as sessao:
        gravar(sessao, execucao_id, [Resposta(1, id_, True)])
        sessao.rollback()
    assert ler_gravadas(motor, execucao_id) == []


def test_gravar_recusa_tudo_se_uma_resposta_nao_serve(motor):
    execucao_id, outra = montar(motor, varias(6, 0)), montar(motor, varias(1, 0))
    ids = list(map(uuid.UUID, lados(motor, execucao_id)))
    (alheia,) = map(uuid.UUID, lados(motor, outra))
    boa = Resposta(1, ids[0], True)
    problemas = {
        2: (Resposta(2, ids[1], None), "falta preencher"),
        3: (Resposta(3, ids[2], "sim"), "true ou false"),
        4: (Resposta(4, ids[3], 1), "true ou false"),
        5: (Resposta(5, alheia, True), "não é desta execução"),
        6: (Resposta(6, uuid.uuid4(), True), "não é desta execução"),
        7: (Resposta(7, ids[0], True), "mais de uma vez"),
    }
    for numero, (ruim, mensagem) in problemas.items():
        with pytest.raises(ErroLeitura, match=f"Conversa {numero}: .*{mensagem}"):
            gravar_e_confirmar(motor, execucao_id, boa, ruim)
    with pytest.raises(ErroLeitura) as erro:
        gravar_e_confirmar(motor, execucao_id, boa, *(ruim for ruim, _ in problemas.values()))
    assert re.findall(r"Conversa (\d)", str(erro.value)) == list("1234567")
    with pytest.raises(ErroLeitura, match="nenhuma resposta"):
        gravar_e_confirmar(motor, execucao_id)
    with pytest.raises(ErroLeitura, match="não existe"):
        gravar_e_confirmar(motor, uuid.uuid4(), boa)
    assert ler_gravadas(motor, execucao_id) == ler_gravadas(motor, outra) == []


def test_material_devolvido_sem_preencher_e_recusado(motor, tmp_path):
    execucao_id = montar(motor, varias(1, 1))
    caminho = tmp_path / "respostas.yaml"
    caminho.write_text(material_de(motor, execucao_id).respostas, encoding="utf-8")
    _, respostas = ler_respostas(caminho)
    with pytest.raises(ErroLeitura, match="Conversa 1: falta.*\nConversa 2: falta"):
        gravar_e_confirmar(motor, execucao_id, *respostas)


ID = "00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize(
    ("texto", "mensagem"),
    [
        ("execucao: [", "YAML inválido"),
        (f"execucao: {ID}", "só `execucao` e `conversas`"),
        ("execucao: abc\nconversas: []", "execucao: o identificador"),
        (f"execucao: {ID}\nconversas: []", "ao menos uma"),
        (f"execucao: {ID}\nconversas: [1]", "item 1"),
        (f"execucao: {ID}\nconversas: [{{id: {ID}}}]", "item 1 .*`numero`"),
        (f"execucao: {ID}\nconversas: [{{numero: 7}}]", "conversa 7: o identificador"),
        (f"execucao: {ID}\nconversas: [{{numero: 7, id: {ID}, nota: x}}]", "conversa 7: .*campo"),
        (
            f"execucao: {ID}\nconversas: [{{numero: 7, id: {ID}, observacao: 3}}]",
            "conversa 7: a observação",
        ),
    ],
)
def test_arquivo_de_respostas_malformado(tmp_path, texto, mensagem):
    caminho = tmp_path / "respostas.yaml"
    caminho.write_text(texto, encoding="utf-8")
    with pytest.raises(ErroLeitura, match=mensagem) as erro:
        ler_respostas(caminho)
    assert str(caminho) in str(erro.value)


def test_arquivo_de_respostas_que_nao_existe(tmp_path):
    with pytest.raises(ErroLeitura, match="não existe"):
        ler_respostas(tmp_path / "nada.yaml")
