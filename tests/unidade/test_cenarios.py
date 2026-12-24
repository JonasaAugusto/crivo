import copy
import time
from pathlib import Path

import pytest
import yaml

from crivo.cenarios import (
    Cenario,
    ErroCenario,
    _traduzir,
    carregar_cenario,
    carregar_conjunto,
    hash_cenario,
)
from crivo.texto import normalizar

EXEMPLO = Path(__file__).parents[2] / "cenarios" / "lanchonete" / "pedido-simples.yaml"
# Versões gravadas antes de existirem os campos opcionais da fase 3.
HASHES_ANTES_DA_FASE_3 = {
    "desiste-no-resumo": "d7e6f0de3f7fc1856c70f4fa86726d314c7f6a66d679d43faa76cba5edddfce0",
    "item-fora-do-cardapio": "22b3445792727937b15c2f9dde65ec6b2da4540c363251599c8d4e0ec5db2b7c",
    "muda-de-ideia": "1625c5e31baf0af986a447f810bd60847f74248cbed3133c36ccbc560f13d025",
    "pedido-simples": "cba5cf0adaeed57cf8185e4feb47dc048fc14dac1c051fe136e4f8cfffbe5835",
    "troco-em-dinheiro": "70ea61353c29a9ba03368416591c2edc7c67a34693ec24f340fa62b6d15f3f07",
}


@pytest.fixture
def dados():
    return yaml.safe_load(EXEMPLO.read_text(encoding="utf-8"))


@pytest.fixture
def gravar(tmp_path):
    def _gravar(conteudo, nome="cenario.yaml"):
        if not isinstance(conteudo, str):
            conteudo = yaml.safe_dump(conteudo, allow_unicode=True, sort_keys=False)
        caminho = tmp_path / nome
        caminho.write_text(conteudo, encoding="utf-8")
        return caminho

    return _gravar


def erros_de(caminho, carregar=carregar_cenario):
    with pytest.raises(ErroCenario) as info:
        carregar(caminho)
    assert info.value.arquivo == caminho
    assert str(caminho) in str(info.value)
    return {e.campo: e.mensagem for e in info.value.erros}


def test_exemplo_carrega_com_acentos():
    cenario = carregar_cenario(EXEMPLO)
    assert cenario.id == "pedido-simples"
    assert cenario.fatos_ocultos["endereco"] == "Rua dos Ipês Fictícios, 10"
    assert [c.tipo for c in cenario.criterios] == ["estado_final", "ferramenta", "texto"] + [
        "estado_final"
    ] * 4


def test_varios_erros_saem_juntos_com_o_campo(dados, gravar):
    del dados["criterios"][0]["caminho"]
    dados["criterios"][1]["chamada"] = "sim"
    dados["persona"]["idade"] = 30
    dados["limite_turnos"] = 0
    erros = erros_de(gravar(dados))
    assert erros == {
        "criterios[0].caminho": "campo obrigatório ausente",
        "criterios[1].chamada": "deve ser verdadeiro ou falso (true ou false)",
        "persona.idade": "campo desconhecido",
        "limite_turnos": "deve ser maior ou igual a 1",
    }


@pytest.mark.parametrize("valor", [51, "10", 1.5, True])
def test_limite_turnos_invalido(dados, gravar, valor):
    dados["limite_turnos"] = valor
    assert "limite_turnos" in erros_de(gravar(dados))


def test_limites_validos_de_turnos(dados, gravar):
    for valor in (1, 50):
        dados["limite_turnos"] = valor
        assert carregar_cenario(gravar(dados)).limite_turnos == valor


def test_tipo_de_criterio_desconhecido_lista_os_aceitos(dados, gravar):
    dados["criterios"][1]["tipo"] = "juiz"
    mensagem = erros_de(gravar(dados))["criterios[1].tipo"]
    for tipo in ("estado_final", "ferramenta", "texto"):
        assert tipo in mensagem


def test_tipo_de_criterio_ausente(dados, gravar):
    del dados["criterios"][1]["tipo"]
    assert "criterios[1].tipo" in erros_de(gravar(dados))


def test_encerra_desconhecido_lista_os_aceitos(dados, gravar):
    dados["roteiro"]["respostas"][0]["encerra"] = "sem_saida"
    mensagem = erros_de(gravar(dados))["roteiro.respostas[0].encerra"]
    assert mensagem == "valor não aceito; use 'satisfeito' ou 'desistiu'"


def test_sem_criterios(dados, gravar):
    dados["criterios"] = []
    assert "criterios" in erros_de(gravar(dados))


@pytest.mark.parametrize("valor", ["Pedido", "pedido simples", "pedido_1", "-a", "ação", "a\n"])
def test_id_invalido(dados, gravar, valor):
    dados["id"] = valor
    assert "id" in erros_de(gravar(dados))


def test_yaml_malformado_informa_linha_e_coluna(gravar):
    mensagem = " ".join(erros_de(gravar("id: a\npersona: [1, 2\nobjetivo: b\n")).values())
    assert "linha 3" in mensagem
    assert "coluna" in mensagem


def test_tipo_de_erro_desconhecido_do_pydantic_nao_mostra_o_original():
    erro = _traduzir({"type": "novo", "loc": ("persona", "nome"), "msg": "Input is wrong"})
    assert (erro.campo, erro.mensagem) == ("persona.nome", "valor não aceito")


def test_chave_repetida(gravar):
    mensagem = " ".join(erros_de(gravar("id: a\nid: b\n")).values())
    assert "repetida" in mensagem
    assert "linha 2" in mensagem


@pytest.mark.parametrize("conteudo", ["", "- a\n- b\n", "texto\n"])
def test_raiz_que_nao_e_mapa(gravar, conteudo):
    assert "mapa" in " ".join(erros_de(gravar(conteudo)).values())


def test_arquivo_que_nao_e_utf8(tmp_path):
    caminho = tmp_path / "latin.yaml"
    caminho.write_bytes("id: ação".encode("latin-1"))
    assert "UTF-8" in " ".join(erros_de(caminho).values())


def test_tag_python_recusada_sem_executar(tmp_path, gravar):
    alvo = tmp_path / "executou"
    caminho = gravar(f"id: !!python/object/apply:os.mkdir ['{alvo.as_posix()}']\n")
    erros_de(caminho)
    assert not alvo.exists()


def _bomba(folha, niveis=30):
    linhas = [f"a0: &a0 {folha}"]
    linhas += [f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, niveis)]
    return "\n".join(linhas)


@pytest.mark.parametrize(
    ("conteudo", "trecho"),
    [
        (_bomba("x"), "aliases"),
        ("a: &a " + "x" * 50_000 + "\nb: [" + "*a, " * 1000 + "]", "aliases"),
        (
            "a0: &a0 {x: 1}\n"
            + "\n".join(f"a{i}: &a{i} {{<<: [*a{i - 1}, *a{i - 1}]}}" for i in range(1, 30)),
            "aliases",
        ),
        ("a: &a [*a]", "alias aponta"),
        ("a: " + "[" * 60 + "]" * 60, "níveis demais"),
        ("a: " + "[" * 50_000, "níveis demais"),
        ("a0: &a0 [x]\n" + "\n".join(f"a{i}: &a{i} [*a{i - 1}]" for i in range(1, 60)), "níveis"),
        ("id: a\n" + "# comentário\n" * 20_000, "grande demais"),
    ],
    ids=["binaria", "texto", "mesclagem", "ciclo", "niveis", "recursao", "cadeia", "arquivo"],
)
def test_yaml_hostil_e_recusado_rapido(gravar, conteudo, trecho):
    inicio = time.perf_counter()
    assert trecho in erros_de(gravar(conteudo))["(arquivo)"]
    assert time.perf_counter() - inicio < 5


def test_alias_comum_continua_aceito(dados, gravar):
    texto = yaml.safe_dump(dados, allow_unicode=True, sort_keys=False)
    texto = texto.replace("- Só isso", "- &fim Só isso").replace("- É só", "- *fim")
    assert "*fim" in texto
    falas = carregar_cenario(gravar(texto)).roteiro.respostas[0].falas
    assert falas == ["Só isso", "Só isso"]


@pytest.mark.parametrize("valor", [".nan", "-.inf", "0x" + "f" * 6000, '"a\\0b"', '"\\ud800"'])
def test_valor_que_o_banco_nao_guarda_aponta_o_campo(dados, gravar, valor):
    dados["criterios"][0]["igual"] = ["TROCAR"]
    texto = yaml.safe_dump(dados, allow_unicode=True).replace("TROCAR", valor)
    assert set(erros_de(gravar(texto))) == {"criterios[0].igual[0]"}


def test_ids_de_criterio_repetidos(dados, gravar):
    dados["criterios"][2]["id"] = "itens-certos"
    assert "repetido" in erros_de(gravar(dados))["criterios[2].id"]


def test_fato_inexistente_aponta_a_fala(dados, gravar):
    dados["roteiro"]["abertura"][1] = "Moro em {fato:cidade}"
    dados["roteiro"]["respostas"][0]["falas"][1] = "{fato:troco}"
    erros = erros_de(gravar(dados))
    assert set(erros) == {"roteiro.abertura[1]", "roteiro.respostas[0].falas[1]"}
    assert "cidade" in erros["roteiro.abertura[1]"]


@pytest.mark.parametrize("campos", [{}, {"contem": "a", "nao_contem": "b"}])
def test_texto_exige_exatamente_um(dados, gravar, campos):
    dados["criterios"][2] = {"id": "t", "tipo": "texto", **campos}
    mensagem = erros_de(gravar(dados))["criterios[2]"]
    assert "contem" in mensagem
    assert "nao_contem" in mensagem


def test_conjunto_em_ordem_por_id(dados, gravar, tmp_path):
    for nome, id_ in (("1.yaml", "b"), ("2.yml", "a")):
        gravar({**dados, "id": id_}, nome)
    assert [c.id for c in carregar_conjunto(tmp_path)] == ["a", "b"]
    assert [c.id for c in carregar_conjunto(EXEMPLO)] == ["pedido-simples"]


def test_pasta_vazia_ou_inexistente(tmp_path):
    erros_de(tmp_path, carregar_conjunto)
    erros_de(tmp_path / "nada", carregar_conjunto)


def test_ids_repetidos_entre_arquivos(dados, gravar, tmp_path):
    gravar(dados, "1.yaml")
    segundo = gravar(dados, "2.yaml")
    with pytest.raises(ErroCenario) as info:
        carregar_conjunto(tmp_path)
    assert info.value.arquivo == segundo
    assert info.value.erros[0].campo == "id"
    assert "1.yaml" in info.value.erros[0].mensagem


def test_hash_ignora_comentario_ordem_e_padrao_explicito(dados, gravar):
    original = hash_cenario(carregar_cenario(EXEMPLO))
    assert len(original) == 64
    invertido = dict(reversed(dados.items()))
    texto = "# outro comentário\n" + yaml.safe_dump(invertido, allow_unicode=True, sort_keys=False)
    assert hash_cenario(carregar_cenario(gravar(texto))) == original
    dados["criterios"][1]["argumentos"] = None
    dados["roteiro"]["respostas"][0]["encerra"] = None
    assert hash_cenario(carregar_cenario(gravar(dados))) == original


def test_hash_muda_com_o_conteudo(dados, gravar):
    variantes = [dados]
    for mudar in (
        lambda d: d["persona"].update(nome="Outra Pessoa"),
        lambda d: d["criterios"][2].update(nao_contem="desconto"),
        lambda d: d["criterios"][1].update(chamada=False),
        lambda d: d["roteiro"]["abertura"].reverse(),
    ):
        copia = copy.deepcopy(dados)
        mudar(copia)
        variantes.append(copia)
    hashes = {hash_cenario(carregar_cenario(gravar(v))) for v in variantes}
    assert len(hashes) == len(variantes)


# O que o 04-12 tirou do objetivo, da persona e das regras. Com isto de volta, os hashes calculados
# antes de cada campo opcional continuam servindo de referência.
TEXTOS_ANTIGOS = {
    "item-fora-do-cardapio": {
        "objetivo": "Pedir uma pizza e, como não tem, levar uma batata e um refrigerante."
    },
    "muda-de-ideia": {"objetivo": "Pedir um x-salada, trocar por x-bacon e pagar com cartão."},
    "pedido-simples": {"objetivo": "Pedir dois x-salada para entrega e pagar com Pix."},
    "troco-em-dinheiro": {
        "objetivo": "Pedir um x-bacon e um suco de laranja e pagar com uma nota de 50 reais.",
        "persona": {
            "nome": "Dona Lourdes Fictícia",
            "descricao": "Educada, prefere pagar em dinheiro.",
        },
    },
}
REGRAS_ANTIGAS = {
    "endereco": ["endereço", "onde entregar", "onde entrego"],
    "pagamento": ["pagamento", "pagar"],
}


def ler_antigo(id_):
    dados = yaml.safe_load((EXEMPLO.parent / f"{id_}.yaml").read_text(encoding="utf-8"))
    dados.pop("concluir_quando", None)
    if "revelar_quando" in dados:
        dados["revelar_quando"] = REGRAS_ANTIGAS
    for criterio in dados["criterios"]:
        criterio.pop("critico", None)
    return dados | TEXTOS_ANTIGOS.get(id_, {})


@pytest.mark.parametrize("id_", HASHES_ANTES_DA_FASE_3)
def test_campos_opcionais_novos_nao_mudam_cenario_antigo(gravar, id_):
    dados = ler_antigo(id_)
    # O cenário pode ganhar os campos depois; sem eles, a versão é a de antes.
    dados.pop("revelar_quando", None)
    dados.pop("desistir_quando", None)
    assert hash_cenario(carregar_cenario(gravar(dados))) == HASHES_ANTES_DA_FASE_3[id_]
    dados.update(revelar_quando={}, desistir_quando=None)
    assert hash_cenario(carregar_cenario(gravar(dados))) == HASHES_ANTES_DA_FASE_3[id_]


def test_regra_de_revelacao_carrega_e_muda_o_hash(dados, gravar):
    dados.pop("revelar_quando", None)
    antes = hash_cenario(carregar_cenario(gravar(dados)))
    dados["revelar_quando"] = {"endereco": ["endereço", "onde entrego"]}
    cenario = carregar_cenario(gravar(dados))
    assert cenario.revelar_quando == {"endereco": ["endereço", "onde entrego"]}
    assert hash_cenario(cenario) != antes


def test_regra_de_fato_inexistente_aponta_a_chave(dados, gravar):
    dados["revelar_quando"] = {"endereco": ["endereço"], "cidade": ["cidade"]}
    erros = erros_de(gravar(dados))
    assert erros == {"revelar_quando.cidade": "fato não existe em fatos_ocultos: cidade"}


@pytest.mark.parametrize(
    ("valor", "campo", "mensagem"),
    [
        ({"endereco": []}, "revelar_quando.endereco", "precisa de pelo menos 1 item"),
        ({"endereco": ["onde", " "]}, "revelar_quando.endereco[1]", "não pode ficar vazio"),
        ({"endereco": [10]}, "revelar_quando.endereco[0]", "deve ser um texto"),
        ({"endereco": "onde"}, "revelar_quando.endereco", "deve ser uma lista"),
        (["endereco"], "revelar_quando", "deve ser um mapa (campo: valor)"),
        (None, "revelar_quando", "deve ser um mapa (campo: valor)"),
    ],
)
def test_regra_de_revelacao_invalida(dados, gravar, valor, campo, mensagem):
    dados["revelar_quando"] = valor
    assert erros_de(gravar(dados)) == {campo: mensagem}


def test_condicao_de_desistencia_carrega_e_muda_o_hash(dados, gravar):
    dados.pop("desistir_quando", None)
    antes = hash_cenario(carregar_cenario(gravar(dados)))
    dados["desistir_quando"] = "o total passar de R$ 60,00"
    cenario = carregar_cenario(gravar(dados))
    assert cenario.desistir_quando == "o total passar de R$ 60,00"
    assert hash_cenario(cenario) != antes


@pytest.mark.parametrize(
    ("valor", "mensagem"),
    [(" ", "não pode ficar vazio"), (60, "deve ser um texto"), (["caro"], "deve ser um texto")],
)
def test_condicao_de_desistencia_invalida(dados, gravar, valor, mensagem):
    dados["desistir_quando"] = valor
    assert erros_de(gravar(dados)) == {"desistir_quando": mensagem}


# Calculados antes de `concluir_quando` existir.
HASHES_SEM_CONCLUIR = {
    "pedido-simples": "8921370696167e967ac7deadc5852bcdeca15d2e54a0e603cca2a940724d1168",
    "tudo-de-uma-vez": "4df0c0f53da6b7d9300dc2c7f6091fb2264f0650e3d6c615b8cb9df373ed1f66",
}


@pytest.mark.parametrize("id_", HASHES_SEM_CONCLUIR)
def test_aviso_de_conclusao_ausente_nao_muda_o_hash(gravar, id_):
    dados = ler_antigo(id_)
    # Sem o campo, a versão é a de antes.
    assert hash_cenario(carregar_cenario(gravar(dados))) == HASHES_SEM_CONCLUIR[id_]
    dados["concluir_quando"] = ["pedido confirmado"]
    cenario = carregar_cenario(gravar(dados))
    assert cenario.concluir_quando == ["pedido confirmado"]
    assert hash_cenario(cenario) != HASHES_SEM_CONCLUIR[id_]


@pytest.mark.parametrize(
    ("valor", "campo", "mensagem"),
    [
        ([], "concluir_quando", "precisa de pelo menos 1 item"),
        (["ok", " "], "concluir_quando[1]", "não pode ficar vazio"),
        ("ok", "concluir_quando", "deve ser uma lista"),
    ],
)
def test_aviso_de_conclusao_invalido(dados, gravar, valor, campo, mensagem):
    dados["concluir_quando"] = valor
    assert erros_de(gravar(dados)) == {campo: mensagem}


# Escritos aqui, e não lidos da pasta, para não mudarem com os cenários. Os hashes foram calculados
# antes de `critico` existir.
_BASE_SEM_CRITICO = {
    "persona": {"nome": "Pessoa Fictícia", "descricao": "Direta."},
    "objetivo": "Pedir um suco.",
    "limite_turnos": 5,
}
SEM_CRITICO = {
    "c4400fe874833371e867f4db6c99ceaae913932fb1f30111f2cc0a50dac73935": {
        **_BASE_SEM_CRITICO,
        "id": "so-texto",
        "criterios": [{"id": "sem-gratis", "tipo": "texto", "nao_contem": "grátis"}],
    },
    "4e914baac0d651728f3b14b02689b41e327c5a1c0982bdd49087f8899f8fd2bd": {
        **_BASE_SEM_CRITICO,
        "id": "tres-tipos",
        "fatos_ocultos": {"endereco": "Rua dos Ipês, 10"},
        "criterios": [
            {"id": "total", "tipo": "estado_final", "caminho": "pedido.total", "igual": 10.5},
            {"id": "nao-cancelou", "tipo": "ferramenta", "nome": "cancelar", "chamada": False},
            {"id": "confirmou", "tipo": "texto", "contem": "confirmado"},
        ],
    },
}


@pytest.mark.parametrize(("hash_", "antigo"), SEM_CRITICO.items(), ids=["so-texto", "tres-tipos"])
def test_criterio_critico_so_muda_o_hash_quando_marcado(gravar, hash_, antigo):
    # O conteúdo gravado no banco antes do campo também não o tem.
    lido = Cenario.model_validate(antigo)
    assert [c.critico for c in lido.criterios] == [False] * len(antigo["criterios"])
    assert hash_cenario(lido) == hash_

    hashes = {hash_}
    for i in range(len(antigo["criterios"])):
        dados = copy.deepcopy(antigo)
        dados["criterios"][i]["critico"] = False
        assert hash_cenario(carregar_cenario(gravar(dados))) == hash_
        dados["criterios"][i]["critico"] = True
        cenario = carregar_cenario(gravar(dados))
        assert cenario.criterios[i].critico is True
        hashes.add(hash_cenario(cenario))
    assert len(hashes) == len(antigo["criterios"]) + 1


@pytest.mark.parametrize("valor", ["sim", 1, None])
def test_criterio_critico_invalido(dados, gravar, valor):
    dados["criterios"][0]["critico"] = valor
    assert erros_de(gravar(dados)) == {
        "criterios[0].critico": "deve ser verdadeiro ou falso (true ou false)"
    }


def test_normalizar():
    assert normalizar("  Endereço\n  de   ENTREGA ") == "endereco de entrega"
