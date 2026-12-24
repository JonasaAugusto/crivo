"""Só dados fictícios: os números são calculados aqui, a partir de sequências inventadas."""

import copy
import random
import time
from dataclasses import replace

import pytest

from crivo.adaptadores import LIMITE_ERRO, AgenteFuncao, ErroDoAgente, descrever_erro
from crivo.avaliadores import LIMITE_EVIDENCIA, avaliar
from crivo.cenarios import Cenario
from crivo.contratos import (
    ChamadaFerramenta,
    ResultadoConversa,
    SinalSimulador,
    Turno,
    Veredito,
)
from crivo.conversa import conversar
from crivo.dados_pessoais import conhecidos_do_cenario, mascarar, mascarar_texto, proteger
from crivo.usuario_simulado import UsuarioRoteirizado
from crivo.verificador_simulador import LIMITE_TRECHO, verificar


def _digito(valores, maior_peso):
    pesos = [2 + i % (maior_peso - 1) for i in range(len(valores))]
    resto = sum(v * p for v, p in zip(reversed(valores), pesos, strict=True)) % 11
    return 0 if resto < 2 else 11 - resto


def _completar(base, maior_peso):
    for _ in range(2):
        base += str(_digito([ord(c) - 48 for c in base], maior_peso))
    return base


def cpf(base="123123123"):
    return _completar(base, 11)


def cnpj(base="112223330001"):
    return _completar(base, 9)


def cartao(prefixo, tamanho=16):
    """Prefixo, zeros e o dígito de Luhn: tem a forma de um cartão e não é de ninguém."""
    base = prefixo.ljust(tamanho - 1, "0")
    soma = 0
    for i, c in enumerate(reversed(base)):
        valor = int(c) * (2 - i % 2)
        soma += valor - 9 if valor > 9 else valor
    return base + str(-soma % 10)


def formatar(modelo, valor):
    """Troca cada # do modelo por um caractere do valor."""
    caracteres = iter(valor)
    texto = "".join(next(caracteres) if c == "#" else c for c in modelo)
    assert next(caracteres, None) is None
    return texto


# Texto em volta do dado: colado, entre sinais, em outra linha, no meio da frase.
MOLDURAS = ["{}", "é {}.", "({})", "a:{};b", "Dado\n{}\nfim", '"{}"', "ok{}ok", "1) {}, 2 itens"]


def confere(dado, marca, molduras=MOLDURAS):
    for moldura in molduras:
        texto = moldura.format(dado)
        assert mascarar_texto(texto) == moldura.format(marca), repr(texto)


@pytest.mark.parametrize(
    "modelo",
    [
        "###.###.###-##",
        "###########",
        "### ### ### ##",
        "#########-##",
        "######### ##",
        "###-###-###-##",
        "###.###.###/##",
        "###.###.### - ##",
        "###. ###. ###-##",
        "###.###.###\n-##",
        "###.###.\r\n###-##",
        "###.###.###\u2013##",
        "###.###.###\u2011##",
        "###\u00a0###\u00a0###\u00a0##",
        "###\t###\t###\t##",
        "###.###.\u200b###-##",
        "###_###_###_##",
        "###.###.\n> ###-##",
        "###\n\n###\n\n###\n\n##",
    ],
)
@pytest.mark.parametrize("base", ["123123123", "000111222", "987000321"])
def test_cpf(modelo, base):
    confere(formatar(modelo, cpf(base)), "[CPF]")


def test_cpf_em_algarismos_largos():
    largo = "".join(chr(0xFF10 + int(c)) for c in cpf())
    confere(largo, "[CPF]")


def test_cpf_com_parte_em_negrito():
    assert mascarar_texto(formatar("CPF *###.###.###*-##", cpf())) == "CPF *[CPF]"


def test_cpf_que_nao_e_cpf():
    certo = cpf()
    trocado = certo[:-1] + str((int(certo[-1]) + 1) % 10)
    for texto in (
        formatar("###.###.###-##", trocado),
        "111.111.111-11",
        "000.000.000-00",
        certo + "0",
        "0" + certo,
        formatar("###,###,###,##", certo),
    ):
        assert mascarar_texto(texto) == texto


def test_dado_que_comeca_dentro_de_um_numero_recusado():
    texto = f"lote 123 {formatar('###.###.###-##', cpf())}"
    assert mascarar_texto(texto) == "lote 123 [CPF]"


FORMATOS_CNPJ = [
    "##.###.###/####-##",
    "##############",
    "## ### ### #### ##",
    "########/####-##",
    "##.###.###/#### - ##",
    "##.###.###\n/####-##",
    "##-###-###-####-##",
    "##.###.###/####\u2013##",
    "##\u00a0###\u00a0###\u00a0####\u00a0##",
]


@pytest.mark.parametrize("modelo", FORMATOS_CNPJ)
@pytest.mark.parametrize("base", ["112223330001", "000001230001", "987654320002"])
def test_cnpj(modelo, base):
    confere(formatar(modelo, cnpj(base)), "[CNPJ]")


def test_calculo_do_cnpj_alfanumerico_segue_o_exemplo_da_receita():
    assert cnpj("12ABC34501DE") == "12ABC34501DE35"


@pytest.mark.parametrize("modelo", FORMATOS_CNPJ)
@pytest.mark.parametrize("base", ["12ABC34501DE", "ZX9000YW0001", "A1B2C3D4E5F6"])
def test_cnpj_alfanumerico(modelo, base):
    molduras = [m for m in MOLDURAS if "ok" not in m] + ["CNPJ{}", "CNPJ:{}"]
    confere(formatar(modelo, cnpj(base)), "[CNPJ]", molduras)
    confere(formatar(modelo, cnpj(base)).lower(), "[CNPJ]", molduras)


def test_cnpj_so_de_letras_precisa_da_barra():
    certo = cnpj("ABCDEFGHIJKL")
    assert mascarar_texto(formatar("##.###.###/####-##", certo)) == "[CNPJ]"
    assert mascarar_texto(certo) == certo


def test_o_que_nao_e_cnpj():
    certo = cnpj("12ABC34501DE")
    for texto in ("00.000.000/0000-00", certo[:-1] + "6", "X" + certo, certo + "9"):
        assert mascarar_texto(texto) == texto
    # Palavras de 2, 3, 3 e 4 letras e um número, em todas as terminações.
    for numero in range(100):
        texto = f"eu vou com dois {numero:02d}"
        assert mascarar_texto(texto) == texto


@pytest.mark.parametrize(
    "dado",
    [
        "ana@exemplo.com",
        "ANA.TESTE+lanche@Loja.Exemplo.com.br",
        "ana_teste-1@sub-dominio.exemplo.com",
        "joão@exemplo.com",
        "o'teste@exemplo.com",
        "123123@exemplo.com",
        "ana@pedido.invalid",
        "ana @ exemplo.com",
        "ana@ exemplo.com",
        "ana@\nexemplo.com",
        "ana\n@exemplo.com",
        "ana\uff20exemplo.com",
        "x" * 80 + "@exemplo.com",
    ],
)
def test_email(dado):
    molduras = [m for m in MOLDURAS if "ok" not in m]
    confere(dado, "[E-MAIL]", [*molduras, "mailto:{}", "<{}>", "{0}/{0}"])


def test_email_colado_leva_as_palavras_vizinhas():
    assert mascarar_texto("e-mail:ana@exemplo.comobrigada!") == "e-mail:[E-MAIL]!"
    assert mascarar_texto("- ana@exemplo.com, bia@exemplo.com") == "- [E-MAIL], [E-MAIL]"


@pytest.mark.parametrize(
    "texto",
    [
        "siga @loja_ficticia",
        "veja @loja.nova hoje",
        "2 x-salada @ 22,00",
        "ana@localhost",
        "@exemplo.com",
        "o arroba (@) fica no meio. com certeza",
        "3@1.50",
    ],
)
def test_o_que_nao_e_email(texto):
    assert mascarar_texto(texto) == texto


CHAVE = "00c0ffee1234" + "4abc" + "8def" + "0123456789ab"


@pytest.mark.parametrize(
    "modelo",
    [
        "########-####-####-####-############",
        "########\u2011####\u2011####\u2011####\u2011############",
        "########-####-\n####-####-############",
        "######## - #### - #### - #### - ############",
        "################################",
        "######## #### #### #### ############",
        "########\n####\n####\n####\n############",
    ],
)
def test_chave_pix_aleatoria(modelo):
    molduras = [m for m in MOLDURAS if "ok" not in m]
    confere(formatar(modelo, CHAVE), "[CHAVE PIX]", molduras)
    confere(formatar(modelo, CHAVE.upper()), "[CHAVE PIX]", molduras)


def test_chave_pix_colada_em_palavras():
    chave = formatar("########-####-####-####-############", CHAVE)
    assert mascarar_texto(f"chave{chave}obrigada") == "chave[CHAVE PIX]obrigada"


@pytest.mark.parametrize(
    "texto",
    [
        "commit 0614f2c1811d1b847871d1a37d42a24655831289",  # 40 posições
        "resumo " + CHAVE[:12] + "1" + CHAVE[13:],  # não é versão 4
        "PED-2026-0001-0002-000300040005",
    ],
)
def test_o_que_nao_e_chave_pix(texto):
    assert mascarar_texto(texto) == texto


@pytest.mark.parametrize("prefixo", ["4000", "5100123", "2221", "2720", "36", "6000000001"])
@pytest.mark.parametrize(
    "modelo",
    [
        "################",
        "#### #### #### ####",
        "####-####-####-####",
        "####.####.####.####",
        "#### - #### - #### - ####",
        "######## ########",
        "############ ####",
        "#### ####\n#### ####",
        "####\r\n####\r\n####\r\n####",
        "####\u00a0####\u00a0####\u00a0####",
        "####\u2013####\u2013####\u2013####",
    ],
)
def test_cartao(modelo, prefixo):
    confere(formatar(modelo, cartao(prefixo)), "[CARTÃO]")


@pytest.mark.parametrize(
    ("prefixo", "modelo"),
    [
        ("4", "#############"),
        ("4", "#### #### #### #"),
        ("4", "#### ### ### ###"),
        ("30", "#### ###### ####"),
        ("37", "###############"),
        ("37", "#### ###### #####"),
        ("60", "##################"),
        ("60", "#### #### #### #### ###"),
    ],
)
def test_cartao_de_outros_tamanhos(prefixo, modelo):
    confere(formatar(modelo, cartao(prefixo, modelo.count("#"))), "[CARTÃO]")


def test_cartao_com_validade_e_codigo():
    numero = formatar("#### #### #### ####", cartao("4000"))
    assert mascarar_texto(f"{numero} 12/28 123") == "[CARTÃO] 12/28 123"
    assert mascarar_texto(f"pedido 4321 {numero}") == "pedido 4321 [CARTÃO]"


def test_o_que_nao_e_cartao():
    certo = cartao("4000")
    trocado = certo[:-1] + str((int(certo[-1]) + 1) % 10)
    codigo_de_barras = cartao("789", 13)
    for texto in (
        trocado,
        "0" + certo,
        certo + "0000",
        codigo_de_barras,
        cartao("1766500", 13),
        "4444 4444 4444 4444",
        formatar("## ## ## ## ## ## ## ##", certo),
    ):
        assert mascarar_texto(texto) == texto


@pytest.mark.parametrize("ddd", ["11", "21", "55", "85", "99"])
@pytest.mark.parametrize(
    "modelo",
    [
        "(##) 90000-0001",
        "(##)90000-0001",
        "(##) 9 0000-0001",
        "+55(##)9 0000-0001",
        "( ## ) 90000-0001",
        "## 90000-0001",
        "## 90000 0001",
        "## 9 0000 0001",
        "## 900 000 001",
        "##-90000-0001",
        "##.90000.0001",
        "##_90000_0001",
        "##/90000-0001",
        "##900000001",
        "0## 90000-0001",
        "(0##) 90000-0001",
        "(0xx##) 90000-0001",
        "0 15 ## 90000-0001",
        "+55 ## 90000-0001",
        "+55 (##) 90000-0001",
        "+55##900000001",
        "55##900000001",
        "+55 ## 90000\u20110001",
        "+55\u00a0##\u00a090000\u20130001",
        "(##)\n90000-0001",
        "(##) 90000\n0001",
        "(##) 90000-\r\n0001",
        "(##) 3000-0001",
        "## 3000-0001",
        "## 3000 0001",
        "##30000001",
        "+55 ## 3000-0001",
        "55##30000001",
    ],
)
def test_telefone(modelo, ddd):
    confere(formatar(modelo, ddd), "[TELEFONE]")


def test_telefone_em_enderecos_da_internet():
    assert mascarar_texto("https://wa.me/5511900000001?text=oi") == (
        "https://wa.me/[TELEFONE]?text=oi"
    )
    assert mascarar_texto("tel:+5511900000001") == "tel:[TELEFONE]"
    # Celular copiado do WhatsApp vem entre marcas invisíveis de direção do texto.
    assert mascarar_texto("\u202a+55 11 90000\u20110001\u202c") == "\u202a[TELEFONE]\u202c"


@pytest.mark.parametrize(
    "texto",
    [
        "90000-0001",  # sem DDD
        "(20) 90000-0001",  # DDD que não existe
        "(11) 80000-0001",
        "0800 000 0001",
        "+1 (212) 555-0100",
        "0,11900000001",
        "preços em centavos: 969 5082 3172",
        "x-salada 22\n2200\n2600",
        "1190000000100",
        "1766500000",  # horário em segundos
    ],
)
def test_o_que_nao_e_telefone(texto):
    assert mascarar_texto(texto) == texto


def criar_cenario(**campos):
    base = {
        "id": "teste",
        "persona": {"nome": "Ana Exemplo", "descricao": "Direta."},
        "objetivo": "Pedir um lanche.",
        "limite_turnos": 5,
        "criterios": [{"id": "c", "tipo": "texto", "contem": "ok"}],
    }
    return Cenario.model_validate({**base, **campos})


FORMATOS_DO_MESMO_DADO = [
    [formatar("###.###.###-##", cpf()), cpf(), formatar("### ### ### ##", cpf())],
    ["12.ABC.345/01DE-35", "12abc34501de35"],
    ["(11) 90000-0001", "+55 11 90000 0001", "5511900000001", "011 9 0000-0001"],
    ["Ana@Exemplo.com", "ana@exemplo.com", "ana @ exemplo.com"],
    [formatar("#### #### #### ####", cartao("4000")), cartao("4000")],
    [formatar("########-####-####-####-############", CHAVE), CHAVE.upper()],
]


@pytest.mark.parametrize("formatos", FORMATOS_DO_MESMO_DADO)
def test_dado_do_cenario_fica_como_esta_em_qualquer_formato(formatos):
    conhecidos = conhecidos_do_cenario(criar_cenario(fatos_ocultos={"dado": formatos[0]}))
    for texto in formatos:
        frase = f"anotei {texto}, certo?"
        assert mascarar_texto(frase, conhecidos) == frase
        assert mascarar_texto(frase) != frase


@pytest.mark.parametrize(
    "campos",
    [
        {"objetivo": "Informar o telefone (11) 90000-0001."},
        {"persona": {"nome": "Ana", "descricao": "Atende em 11 90000-0001"}},
        {"fatos_ocultos": {"contato": "11900000001"}},
        {"desistir_quando": "não aceitarem o telefone 11900000001"},
        {"criterios": [{"id": "c", "tipo": "texto", "contem": "11900000001"}]},
        {
            "criterios": [
                {"id": "c", "tipo": "estado_final", "caminho": "a", "igual": [{"t": 11900000001}]}
            ]
        },
    ],
    ids=["objetivo", "persona", "fatos", "desistencia", "criterio", "numero"],
)
def test_dado_conhecido_vem_de_qualquer_campo_do_cenario(campos):
    conhecidos = conhecidos_do_cenario(criar_cenario(**campos))
    assert mascarar_texto("ligo no 11 90000-0001", conhecidos) == "ligo no 11 90000-0001"


def test_dado_parecido_com_o_do_cenario_e_mascarado():
    conhecidos = conhecidos_do_cenario(criar_cenario(fatos_ocultos={"t": "11 90000-0001"}))
    texto = "11 90000-0001, 11 90000-0002 e 21 90000-0001"
    assert mascarar_texto(texto, conhecidos) == "11 90000-0001, [TELEFONE] e [TELEFONE]"


def test_mascarar_percorre_a_estrutura_sem_alterar_a_original():
    estado = {
        "pedido": {
            "cpf": cpf(),
            "cpf_numero": int(cpf()),
            "cpf_sem_zero": int(cpf("010002000")),
            "contatos": ["(11) 90000-0001", {"fixo": 1130000001}],
            "total_centavos": 4900,
            "pago": True,
            "desconto": 0.5,
            "troco": None,
        },
        cpf(): "chave também muda",
    }
    original = copy.deepcopy(estado)
    assert mascarar(estado) == {
        "pedido": {
            "cpf": "[CPF]",
            "cpf_numero": "[CPF]",
            "cpf_sem_zero": "[CPF]",
            "contatos": ["[TELEFONE]", {"fixo": "[TELEFONE]"}],
            "total_centavos": 4900,
            "pago": True,
            "desconto": 0.5,
            "troco": None,
        },
        "[CPF]": "chave também muda",
    }
    assert estado == original


def test_chaves_mascaradas_nao_se_sobrepoem():
    um, dois, tres = cpf("123123123"), cpf("321321321"), cpf("213213213")
    original = {
        um: 1,
        f"cliente {dois}": 2,
        dois: {"ana@exemplo.com": 3, "bia@exemplo.com": 4},
        "[CPF]": 5,  # já estava assim, e continua sendo dela
        tres: 6,
        str(int(cpf("010002000"))): 7,  # um inteiro como chave vira texto no JSON
        "4900": 8,
    }
    mascarado = mascarar(original)
    assert mascarado == {
        "[CPF] (2)": 1,
        "cliente [CPF]": 2,
        "[CPF] (3)": {"[E-MAIL]": 3, "[E-MAIL] (2)": 4},
        "[CPF]": 5,
        "[CPF] (4)": 6,
        "[CPF] (5)": 7,
        "4900": 8,
    }
    assert list(mascarado)[:2] == ["[CPF] (2)", "cliente [CPF]"]  # a ordem é a original
    assert mascarar(mascarado) == mascarado


def test_chave_escrita_no_cenario_nao_muda():
    criterio = {
        "id": "c",
        "tipo": "ferramenta",
        "nome": "f",
        "chamada": True,
        "argumentos": {"ana@exemplo.com": 1},
    }
    conhecidos = conhecidos_do_cenario(criar_cenario(criterios=[criterio]))
    assert mascarar({"ana@exemplo.com": 1, "bia@exemplo.com": 2}, conhecidos) == {
        "ana@exemplo.com": 1,
        "[E-MAIL]": 2,
    }


@pytest.mark.parametrize(
    "valor",
    [0, -11900000001, 999_999_999, 1766500000000, 10**5000],
    ids=["zero", "negativo", "curto", "horario", "enorme"],
)
def test_inteiro_que_nao_e_dado_pessoal(valor):
    assert mascarar(valor) == valor
    assert type(mascarar(valor)) is int


def test_inteiro_conhecido_do_cenario_continua_inteiro():
    conhecidos = conhecidos_do_cenario(criar_cenario(fatos_ocultos={"t": "(11) 90000-0001"}))
    assert mascarar([11900000001, 11900000002], conhecidos) == [11900000001, "[TELEFONE]"]


def veredito(evidencia):
    return Veredito("c", "texto", "falhou", evidencia, "texto@1")


def test_proteger_cobre_tudo_o_que_e_gravado():
    dado = cpf()
    resultado = ResultadoConversa(
        cenario_id="teste",
        semente=1190000001,
        turnos=(
            Turno("cliente", "meu número é 11 90000-0001"),
            Turno("agente", f"CPF {dado}", (ChamadaFerramenta("buscar", {"cpf": dado, "n": 2}),)),
        ),
        encerramento="erro_agente",
        estado_final={"cliente": {"cpf": dado}},
        erro=f"cadastro {dado} não existe",
        simulador_invalido=(SinalSimulador("inventou_fato", 1, f"sou {dado}"),),
    )
    cenario = criar_cenario(fatos_ocultos={"telefone": "11 90000-0001"})
    protegido, vereditos = proteger(cenario, resultado, [veredito(f'cpf = "{dado}"')])
    assert protegido == ResultadoConversa(
        cenario_id="teste",
        semente=1190000001,
        turnos=(
            Turno("cliente", "meu número é 11 90000-0001"),
            Turno("agente", "CPF [CPF]", (ChamadaFerramenta("buscar", {"cpf": "[CPF]", "n": 2}),)),
        ),
        encerramento="erro_agente",
        estado_final={"cliente": {"cpf": "[CPF]"}},
        erro="cadastro [CPF] não existe",
        simulador_invalido=(SinalSimulador("inventou_fato", 1, "sou [CPF]"),),
    )
    assert vereditos == [veredito('cpf = "[CPF]"')]
    assert proteger(cenario, protegido, vereditos) == (protegido, vereditos)
    assert dado in resultado.turnos[1].texto


def test_proteger_preserva_o_que_nao_foi_informado():
    resultado = ResultadoConversa("teste", 1, (Turno("agente", "oi", None),), "satisfeito", None)
    assert proteger(criar_cenario(), resultado, []) == (resultado, [])


@pytest.mark.parametrize(
    "pedaco",
    [
        "a",
        "9",
        " ",
        "@",
        "a@",
        "a.",
        "1 ",
        "55 ",
        "( 11",
        "2222 2222 2222 22 ",
        "4444 ",
        "11 90000-000 ",
        "11 90000-0001 ",
        "abcdabcd-abcd-",
        "ana@exemplo.com ",
        "1a ",
    ],
)
def test_texto_de_1_mib_termina_rapido_e_mascarar_de_novo_nao_muda(pedaco):
    texto = (pedaco * (2**20 // len(pedaco) + 1))[: 2**20]
    inicio = time.perf_counter()
    mascarado = mascarar_texto(texto)
    # O tempo cresce junto com o texto. A folga é para máquina ocupada; uma busca quadrática
    # passaria de longe.
    assert time.perf_counter() - inicio < 10
    assert mascarar_texto(mascarado) == mascarado


@pytest.mark.parametrize(
    "texto",
    [
        "Total: R$ 1.234,56, entrega R$ 5,00 e troco para R$ 100,00",
        "R$ 12.345.678,90",
        "x-salada R$ 22,00\nx-bacon R$ 26,00\nbatata R$ 15,00",
        "Rua dos Ipês Fictícios, 10 - CEP 00000-000",
        "Rua do Farol de Mentira, 1188 - 01000-000",
        "Avenida Inventada 11 CEP 22000000",
        "pedido 48213, código A7X9",
        "Pedido nº PED-2026-000123 confirmado às 19:45 de 23/12/2026",
        "2026-12-23T19:45:10.123456",
        "2 x-salada, 1 x-bacon, 10 batatas, 12 refrigerantes de 350 ml",
        "10 20 30 40 50 60 70 80",
        "de segunda a sexta, das 11 às 23h; sábado 12-22",
        "versão 1.0.0.12, porta 127.0.0.1:55432",
        "código de barras 7890000000017",
    ],
)
def test_texto_comum_de_lanchonete_nao_muda(texto):
    assert mascarar_texto(texto) == texto


def test_dado_cortado_no_trecho_ou_na_evidencia():
    escrito = formatar("###.###.###-##", cpf())
    email = "ana.teste@exemplo.com"
    turnos = (Turno("cliente", f"sou {escrito}"), Turno("agente", f"certo, {email}"))
    invalido = (SinalSimulador("inventou_fato", 1, f"sou {escrito[:9]}"),)
    resultado = ResultadoConversa("teste", 1, turnos, "satisfeito", {}, None, invalido)
    evidencias = [
        f'"x" no turno 1: "sou {escrito[:12]}..."',
        f'"x" no turno 1: "{escrito[5:]} é o meu"',
        f'"x" no turno 2: "certo, {email[:13]}..."',
        'total = "4900..."',
    ]
    protegido, vereditos = proteger(criar_cenario(), resultado, list(map(veredito, evidencias)))
    assert protegido.simulador_invalido[0].trecho == "sou [CPF]"
    assert [v.evidencia for v in vereditos] == [
        '"x" no turno 1: "sou [CPF]..."',
        '"x" no turno 1: "[CPF] é o meu"',
        '"x" no turno 2: "certo, [E-MAIL]..."',
        'total = "4900..."',
    ]
    assert proteger(criar_cenario(), protegido, vereditos) == (protegido, vereditos)


# Nenhum tem as letras do texto em volta: qualquer pedaço que sobre é visto.
CORTAVEIS = {
    "CPF": [formatar("###.###.###-##", cpf()), cpf()],
    "E-MAIL": ["quem.sumiu@exemplo.com.br"],
    "TELEFONE": ["(11) 90000-0001"],
}
CORTAVEIS_EM_LISTA = [(tipo, dado) for tipo, dados in CORTAVEIS.items() for dado in dados]


def sem_pedaco(texto, tipo, dado, em_volta="z"):
    """Além da marca inteira, só pode sobrar o texto em volta."""
    resto = texto.replace(f"[{tipo}]", "")
    assert not set(resto.casefold()) & (set(dado.casefold()) - set(em_volta + " .")), texto


@pytest.mark.parametrize(("tipo", "dado"), CORTAVEIS_EM_LISTA)
def test_corte_do_erro_nao_deixa_pedaco_do_dado(tipo, dado):
    cenario = criar_cenario(roteiro={"abertura": ["Oi"]})
    for antes in range(LIMITE_ERRO - len(dado) - 25, LIMITE_ERRO + 2):

        def agente(mensagem, contexto, antes=antes):
            raise ErroDoAgente("z" * antes + " " + dado + " " + "z" * 100)

        usuario = UsuarioRoteirizado(cenario, 1)
        resultado = conversar(cenario, AgenteFuncao(agente), usuario, conversa_id="c", semente=1)
        protegido, (veredito,) = proteger(cenario, resultado, avaliar(cenario, resultado))
        assert len(resultado.erro) <= LIMITE_ERRO
        assert protegido.erro.startswith("z" * (min(antes, LIMITE_ERRO - 3)))
        sem_pedaco(protegido.erro, tipo, dado)
        evidencia = veredito.evidencia.removeprefix("O agente falhou: ")
        assert len(veredito.evidencia) <= LIMITE_EVIDENCIA
        sem_pedaco(evidencia, tipo, dado)


def test_erro_curto_ou_ja_descrito_nao_muda():
    assert descrever_erro(ValueError("curto")) == "ValueError: curto"
    descrito = descrever_erro(ValueError("z" * 480 + cpf() + "z"))
    assert descrito == "ValueError: " + "z" * 480 + "..."
    assert descrever_erro(ErroDoAgente(descrito)) == descrito


def test_corte_nao_parte_uma_marca_ja_escrita():
    for antes in range(480, 500):
        erro = descrever_erro(ErroDoAgente("z" * antes + "[CARTÃO] (2)" + "z" * 20))
        assert erro.replace("[CARTÃO] (2)", "").strip("z") == "...", erro


@pytest.mark.parametrize(("tipo", "dado"), CORTAVEIS_EM_LISTA)
def test_corte_da_evidencia_nao_deixa_pedaco_do_dado(tipo, dado):
    criterios = [
        {"id": "e", "tipo": "estado_final", "caminho": "y", "igual": "y"},
        {"id": "f", "tipo": "ferramenta", "nome": "y", "chamada": True, "argumentos": {"y": "y"}},
        {"id": "t", "tipo": "texto", "contem": "yyy"},
    ]
    cenario = criar_cenario(criterios=criterios)
    for n in range(230):
        cheio = f"{'z' * n} {dado} {'z' * 300}"
        # O corte à esquerda cai 60 caracteres antes do que o critério procura.
        fala = f"{'z' * 300} {dado} {'z' * (n % 70)} yyy {'z' * n} {dado} {'z' * 300}"
        chamada = ChamadaFerramenta("y", {"zz": cheio, dado: 1})
        turnos = (Turno("agente", fala, (chamada,)),)
        resultado = ResultadoConversa("teste", 1, turnos, "satisfeito", {"y": {cheio: cheio}})
        _, vereditos = proteger(cenario, resultado, avaliar(cenario, resultado))
        assert [v.resultado for v in vereditos] == ["falhou", "falhou", "passou"]
        estado, ferramenta, texto = (v.evidencia for v in vereditos)
        sem_pedaco(estado.partition("; encontrado ")[2], tipo, dado)
        sem_pedaco(ferramenta.partition("turno 1: ")[2].replace(": 1", ""), tipo, dado)
        sem_pedaco(texto.partition("turno 1: ")[2], tipo, dado, "zy")


def test_evidencia_mascara_o_que_o_json_disfarca():
    """No JSON, a quebra de linha vira barra e n, e o CPF numérico não tem o zero da frente."""
    criterio = {"id": "e", "tipo": "estado_final", "caminho": "y", "igual": "y"}
    cenario = criar_cenario(criterios=[criterio])
    curto = int(cpf("010002000"))
    estado = {"y": {"a": "(11)\n90000-0001", "b": curto, str(curto): "z"}}
    resultado = ResultadoConversa("teste", 1, (), "satisfeito", estado)
    _, (veredito,) = proteger(cenario, resultado, avaliar(cenario, resultado))
    assert veredito.evidencia == (
        'y: esperado "y"; encontrado {"[CPF]": "z", "a": "[TELEFONE]", "b": "[CPF]"}'
    )


@pytest.mark.parametrize(("tipo", "dado"), CORTAVEIS_EM_LISTA)
def test_corte_do_trecho_do_simulador_nao_deixa_pedaco_do_dado(tipo, dado):
    cenario = criar_cenario()
    for n in range(LIMITE_TRECHO):
        fala = f"{'z' * 300} {dado} {'z' * (n % 70)} seja bem-vindo {'z' * n} {dado} {'z' * 300}"
        resultado = ResultadoConversa("teste", 1, (Turno("cliente", fala),), "satisfeito", {})
        sinais = verificar(cenario, resultado.turnos)
        protegido, _ = proteger(cenario, replace(resultado, simulador_invalido=sinais), [])
        (sinal, *_) = protegido.simulador_invalido
        assert "seja bem-vindo" in sinal.trecho
        assert len(sinais[0].trecho) <= LIMITE_TRECHO
        sem_pedaco(sinal.trecho.replace("seja bem-vindo", ""), tipo, dado)


def test_fim_de_frase_no_meio_do_dado_nao_deixa_pedaco():
    partido = formatar("###.###.###-\n##", cpf())
    turnos = (Turno("cliente", f"sou {partido} seja bem-vindo"),)
    sinais = verificar(criar_cenario(), turnos)
    resultado = ResultadoConversa("teste", 1, turnos, "satisfeito", {}, None, sinais)
    protegido, _ = proteger(criar_cenario(), resultado, [])
    assert [s.trecho for s in protegido.simulador_invalido] == ["[CPF] seja bem-vindo", "sou [CPF]"]


def test_proteger_conversa_com_muitos_dados_termina_rapido():
    turnos = (Turno("agente", "11 90000-0001 ana@exemplo.com " * 35_000),)
    resultado = ResultadoConversa("teste", 1, turnos, "satisfeito", {})
    vereditos = [veredito("." * 500)] * 20
    inicio = time.perf_counter()
    proteger(criar_cenario(), resultado, vereditos)
    assert time.perf_counter() - inicio < 10


@pytest.mark.parametrize(
    "texto",
    [
        " ".join(cpf()),
        "ana arroba exemplo ponto com",
        "ana[@]exemplo.com",
        "ana%40exemplo.com",
        "DDD 11, 90000-0001",
        formatar("####,####,####,####", cartao("4000")),
    ],
)
def test_limites_conhecidos(texto):
    """Dados que passam sem marca. Se um deles passar a ser marcado, atualize o topo do módulo."""
    assert mascarar_texto(texto) == texto


@pytest.mark.parametrize(
    ("digitos", "minimo", "maximo"),
    [
        (4, 0, 0),
        (6, 0, 0),
        (8, 0, 0),
        (9, 0, 0),
        (10, 0.2, 0.4),
        (11, 0.05, 0.12),
        (16, 0.02, 0.08),
    ],
)
def test_alarme_falso_em_numero_de_pedido_sem_pontuacao(digitos, minimo, maximo):
    """O custo de não deixar vazar: um número longo pode ter a forma de telefone, CPF ou cartão."""
    sorteio = random.Random(7)  # noqa: S311
    faixa = 10 ** (digitos - 1), 10**digitos
    textos = [f"pedido nº {sorteio.randrange(*faixa)}" for _ in range(3000)]
    taxa = sum(mascarar_texto(t) != t for t in textos) / len(textos)
    assert minimo <= taxa <= maximo
