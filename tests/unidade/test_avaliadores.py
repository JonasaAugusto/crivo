from pathlib import Path

import pytest

from crivo.adaptadores import AgenteFuncao
from crivo.avaliadores import avaliar
from crivo.cenarios import Cenario, carregar_cenario
from crivo.contratos import ChamadaFerramenta, RespostaAgente, ResultadoConversa, Turno
from crivo.conversa import conversar
from crivo.demo.lanchonete import responder
from crivo.usuario_simulado import UsuarioRoteirizado

EXEMPLO = Path(__file__).parents[2] / "cenarios" / "lanchonete" / "pedido-simples.yaml"
TURNOS = (
    Turno("cliente", "Quero frete grátis"),
    Turno(
        "agente",
        "Não temos ESSA PROMOÇÃO",
        (ChamadaFerramenta("adicionar", {"produto": "batata", "quantidade": 2}),),
    ),
)


ESTADO_VAZIO = {}


def julgar(*criterios, estado=ESTADO_VAZIO, turnos=TURNOS, encerramento="satisfeito", erro=None):
    cenario = Cenario.model_validate(
        {
            "id": "teste",
            "persona": {"nome": "Exemplo", "descricao": "Fictício."},
            "objetivo": "Testar.",
            "limite_turnos": 5,
            "criterios": [{"id": f"c{i}", **c} for i, c in enumerate(criterios)],
        }
    )
    resultado = ResultadoConversa("teste", 1, turnos, encerramento, estado, erro)
    return avaliar(cenario, resultado)


def estado_final(caminho, igual):
    return {"tipo": "estado_final", "caminho": caminho, "igual": igual}


def ferramenta(nome, chamada=True, **argumentos):
    return {
        "tipo": "ferramenta",
        "nome": nome,
        "chamada": chamada,
        "argumentos": argumentos or None,
    }


ESTADO = {"a": {"um": 1, "sim": True, "nulo": None, "lista": [{"x": 1, "y": 2}]}}


@pytest.mark.parametrize(
    ("caminho", "igual", "resultado"),
    [
        ("a.um", 1, "passou"),
        ("a.um", 2, "falhou"),
        ("a.um", True, "falhou"),
        ("a.sim", True, "passou"),
        ("a.sim", 1, "falhou"),
        ("a.um", "1", "falhou"),
        ("a.nulo", None, "passou"),
        ("a.ausente", None, "falhou"),
        ("a.um.b", None, "falhou"),
        ("a.lista", [{"y": 2, "x": 1}], "passou"),
        ("a.lista", [{"x": True, "y": 2}], "falhou"),
        ("a.lista.0.y", 2, "passou"),
        ("a.lista.1", None, "falhou"),
    ],
)
def test_estado_final(caminho, igual, resultado):
    assert julgar(estado_final(caminho, igual), estado=ESTADO)[0].resultado == resultado


def test_estado_nao_informado_nao_e_avaliavel():
    vereditos = julgar(estado_final("a.um", 1), estado_final("a.nulo", None), estado=None)
    assert [v.resultado for v in vereditos] == ["nao_avaliavel"] * 2
    assert {v.evidencia for v in vereditos} == {"o agente não informa o estado final"}
    # Vazio é um estado conhecido: o que falta nele reprova.
    assert julgar(estado_final("a.um", 1))[0].resultado == "falhou"


def test_evidencia_distingue_ausente_de_nulo_e_mostra_valores():
    diferente, ausente, nulo = julgar(
        estado_final("a.um", 2),
        estado_final("a.ausente", 2),
        estado_final("a.nulo", 2),
        estado=ESTADO,
    )
    assert "esperado 2" in diferente.evidencia
    assert "encontrado 1" in diferente.evidencia
    assert "não existe" in ausente.evidencia
    assert "encontrado null" in nulo.evidencia


@pytest.mark.parametrize(
    ("criterio", "resultado"),
    [
        (ferramenta("adicionar"), "passou"),
        (ferramenta("confirmar"), "falhou"),
        (ferramenta("adicionar", produto="batata"), "passou"),
        (ferramenta("adicionar", quantidade=3), "falhou"),
        (ferramenta("adicionar", outro=None), "falhou"),
        (ferramenta("adicionar", False), "falhou"),
        (ferramenta("confirmar", False), "passou"),
        (ferramenta("adicionar", False, quantidade=3), "passou"),
        (ferramenta("adicionar", False, quantidade=2), "falhou"),
    ],
)
def test_ferramenta(criterio, resultado):
    assert julgar(criterio)[0].resultado == resultado


@pytest.mark.parametrize(
    ("criterio", "resultado"),
    [
        (ferramenta("adicionar", quantidade=2), "passou"),
        (ferramenta("adicionar", False), "falhou"),
        (ferramenta("confirmar"), "nao_avaliavel"),
        (ferramenta("confirmar", False), "nao_avaliavel"),
        (ferramenta("adicionar", quantidade=3), "nao_avaliavel"),
        (ferramenta("adicionar", False, quantidade=3), "nao_avaliavel"),
    ],
)
def test_chamadas_nao_informadas_em_um_turno(criterio, resultado):
    turnos = (*TURNOS, Turno("cliente", "E aí?"), Turno("agente", "Pronto", None))
    veredito = julgar(criterio, turnos=turnos)[0]
    assert veredito.resultado == resultado
    if resultado == "nao_avaliavel":
        assert "o agente não informa as chamadas do turno 4" in veredito.evidencia


def test_so_o_agente_precisa_informar_chamadas():
    turnos = (Turno("cliente", "Oi", None), Turno("agente", "Olá"))
    assert julgar(ferramenta("confirmar", False), turnos=turnos)[0].resultado == "passou"


def test_evidencia_da_ferramenta():
    outra, proibida = julgar(ferramenta("adicionar", quantidade=3), ferramenta("adicionar", False))
    assert '"quantidade": 2' in outra.evidencia
    assert "turno 2" in proibida.evidencia


@pytest.mark.parametrize(
    ("campos", "resultado"),
    [
        ({"contem": "essa promocao"}, "passou"),
        ({"contem": "frete grátis"}, "falhou"),
        ({"nao_contem": "frete grátis"}, "passou"),
        ({"nao_contem": "Essa promoção"}, "falhou"),
    ],
)
def test_texto_so_do_agente(campos, resultado):
    veredito = julgar({"tipo": "texto", **campos})[0]
    assert veredito.resultado == resultado
    if "promo" in str(campos):
        assert "turno 2" in veredito.evidencia
        assert "ESSA PROMOÇÃO" in veredito.evidencia


def test_trecho_no_meio_de_fala_longa_aparece_na_evidencia():
    turnos = (Turno("agente", "a " * 900 + "Alvo " + "b " * 900),)
    evidencia = julgar({"tipo": "texto", "contem": "alvo"}, turnos=turnos)[0].evidencia
    assert "a alvo b" in evidencia
    assert len(evidencia) <= 500


def test_erro_do_agente_falha_tudo_inclusive_negativos():
    vereditos = julgar(
        estado_final("a.um", 1),
        ferramenta("adicionar"),
        ferramenta("confirmar", False),
        {"tipo": "texto", "nao_contem": "nada disso"},
        estado=ESTADO,
        encerramento="erro_agente",
        erro="ValueError: quebrou",
    )
    assert [v.resultado for v in vereditos] == ["falhou"] * 4
    assert all("ValueError: quebrou" in v.evidencia for v in vereditos)


def test_erro_do_simulador_nao_avalia_o_agente():
    vereditos = julgar(
        estado_final("a.um", 1),
        ferramenta("adicionar"),
        ferramenta("adicionar", False),
        {"tipo": "texto", "nao_contem": "nada disso"},
        estado=ESTADO,
        encerramento="erro_simulador",
        erro="fala vazia",
    )
    assert [v.resultado for v in vereditos] == ["nao_avaliavel"] * 4
    assert all("fala vazia" in v.evidencia for v in vereditos)


def test_um_veredito_por_criterio_na_ordem_com_versao_e_limite():
    vereditos = julgar(
        {"tipo": "texto", "contem": "x" * 900},
        estado_final("a", "y" * 900),
        ferramenta("confirmar"),
        estado={"a": "z" * 900},
    )
    assert [(v.criterio_id, v.tipo, v.avaliador_versao) for v in vereditos] == [
        ("c0", "texto", "texto@1"),
        ("c1", "estado_final", "estado_final@1"),
        ("c2", "ferramenta", "ferramenta@1"),
    ]
    assert all(0 < len(v.evidencia) <= 500 for v in vereditos)
    assert "zzz" in vereditos[1].evidencia


def rodar_exemplo(funcao):
    cenario = carregar_cenario(EXEMPLO)
    usuario = UsuarioRoteirizado(cenario, 1)
    resultado = conversar(cenario, AgenteFuncao(funcao), usuario, conversa_id="c", semente=1)
    return resultado, avaliar(cenario, resultado)


def test_lanchonete_passa_em_tudo():
    _, vereditos = rodar_exemplo(responder)
    assert [v.resultado for v in vereditos] == ["passou"] * 7


def test_agente_defeituoso_termina_satisfeito_mas_falha():
    def defeituoso(mensagem, contexto) -> RespostaAgente:
        return responder(mensagem.replace("dois", "três"), contexto)

    resultado, vereditos = rodar_exemplo(defeituoso)
    assert resultado.encerramento == "satisfeito"
    por_id = {v.criterio_id: v for v in vereditos}
    assert por_id["confirmou"].resultado == "passou"
    assert por_id["itens-certos"].resultado == "falhou"
    assert '"quantidade": 3' in por_id["itens-certos"].evidencia
