import math
import os
import subprocess
import sys
import threading

import pytest

from crivo.adaptadores import AgenteFuncao, ErroConfiguracaoAgente, carregar_agente
from crivo.cenarios import Cenario
from crivo.contratos import (
    ChamadaFerramenta,
    FalaCliente,
    FalaInvalida,
    PararConversa,
    RespostaAgente,
    SimuladorIndisponivel,
    SimuladorInstavel,
    Uso,
)
from crivo.conversa import conversar, derivar_semente
from crivo.usuario_llm import ConversaNaoCabe
from crivo.usuario_simulado import ErroSemRoteiro, UsuarioRoteirizado


def montar(respostas=(), abertura=("oi",), limite=5, **extra):
    return Cenario.model_validate(
        {
            "id": "teste",
            "persona": {"nome": "Cliente Exemplo", "descricao": "Fictício."},
            "objetivo": "Testar.",
            "fatos_ocultos": {"rua": "Rua Fictícia, 1", "eco": "{fato:rua}"},
            "limite_turnos": limite,
            "criterios": [{"id": "c", "tipo": "texto", "contem": "x"}],
            "roteiro": {"abertura": list(abertura), "respostas": list(respostas)},
            **extra,
        }
    )


def rodar(cenario, funcao, semente=1, medidor=None):
    usuario = UsuarioRoteirizado(cenario, semente)
    return conversar(
        cenario,
        AgenteFuncao(funcao),
        usuario,
        conversa_id="c1",
        semente=semente,
        medidor=medidor,
    )


def falas(resultado):
    return [(t.papel, t.texto) for t in resultado.turnos]


TCHAU = {"quando": ["tchau"], "falas": ["Até!"], "encerra": "satisfeito"}


def test_funcao_comum_com_str_e_fala_final_nao_vai_ao_agente():
    recebidas = []

    def agente(mensagem, contexto):
        recebidas.append((mensagem, len(contexto.historico), contexto.conversa_id))
        return "TCHÁU"

    resultado = rodar(montar([TCHAU]), agente)
    assert falas(resultado) == [("cliente", "oi"), ("agente", "TCHÁU"), ("cliente", "Até!")]
    assert resultado.encerramento == "satisfeito"
    assert resultado.erro is None
    assert recebidas == [("oi", 0, "c1")]


def test_funcao_async_com_chamadas():
    chamada = ChamadaFerramenta("anotar", {"n": 1})

    async def agente(mensagem, contexto):
        contexto.estado["n"] = 1
        return RespostaAgente("tchau", (chamada,))

    resultado = rodar(montar([TCHAU]), agente)
    assert resultado.turnos[1].chamadas == (chamada,)
    assert resultado.estado_final == {"n": 1}


def test_estado_nao_vaza_entre_conversas_nem_depois_do_fim():
    guardados = []

    def agente(mensagem, contexto):
        contexto.estado.setdefault("lista", []).append(mensagem)
        guardados.append(contexto.estado)
        return "tchau"

    primeiro = rodar(montar([TCHAU]), agente)
    segundo = rodar(montar([TCHAU]), agente)
    guardados[0]["lista"].append("depois")
    assert primeiro.estado_final == segundo.estado_final == {"lista": ["oi"]}


@pytest.mark.parametrize(
    ("referencia", "trecho"),
    [
        ("crivo.conversa", "pacote.modulo:funcao"),
        ("crivo.conversa:", "pacote.modulo:funcao"),
        ("crivo.nao_existe:f", "não encontrado"),
        ("crivo.conversa:nao_existe", "não existe"),
        ("crivo.adaptadores:LIMITE_ERRO", "não é uma função"),
    ],
)
def test_referencia_invalida(referencia, trecho):
    with pytest.raises(ErroConfiguracaoAgente, match=trecho):
        carregar_agente(referencia)


def test_modulo_que_falha_ao_importar(tmp_path, monkeypatch):
    (tmp_path / "agente_quebrado.py").write_text("1 / 0", encoding="utf-8")
    monkeypatch.syspath_prepend(tmp_path)
    with pytest.raises(ErroConfiguracaoAgente, match="ZeroDivisionError"):
        carregar_agente("agente_quebrado:f")


def test_referencia_valida():
    assert isinstance(carregar_agente("crivo.texto:normalizar"), AgenteFuncao)


CONTINUA = {"quando": ["siga"], "falas": ["segui"]}


@pytest.mark.parametrize(
    ("falha", "trecho"),
    [
        (lambda c: 1 / 0, "ZeroDivisionError"),
        (lambda c: None, "NoneType"),
        (lambda c: RespostaAgente(3), "texto"),
        (lambda c: RespostaAgente("a", ("b",)), "ChamadaFerramenta"),
        (lambda c: RespostaAgente("a", (ChamadaFerramenta("f", {"x": {1}}),)), "JSON"),
    ],
)
def test_erro_do_agente_preserva_turnos(falha, trecho):
    def agente(mensagem, contexto):
        contexto.estado["vistas"] = len(contexto.historico)
        return "siga" if mensagem == "oi" else falha(contexto)

    resultado = rodar(montar([CONTINUA]), agente)
    assert resultado.encerramento == "erro_agente"
    assert trecho in resultado.erro
    assert falas(resultado) == [("cliente", "oi"), ("agente", "siga"), ("cliente", "segui")]
    assert resultado.estado_final == {"vistas": 2}


@pytest.mark.parametrize("uso", [None, Uso(), Uso("modelo-x", 0, 2**31 - 1)])
def test_uso_valido_e_preservado(uso):
    sessao = AgenteFuncao(lambda m, c: RespostaAgente("a", (), uso)).abrir("c", 1)
    assert sessao.responder("oi", ()).uso == uso


@pytest.mark.parametrize(
    ("uso", "trecho"),
    [
        ({"modelo": "x"}, "uso deve ser Uso, não dict"),
        (Uso(modelo=3), "modelo de Uso deve ser str"),
        (Uso(tokens_entrada=-1), "tokens_entrada de Uso deve ficar entre 0 e 2147483647"),
        (Uso(tokens_saida=2**31), "tokens_saida de Uso deve ficar entre 0 e 2147483647"),
        (Uso(tokens_entrada=True), "tokens_entrada de Uso deve ser int, não bool"),
        (Uso(tokens_saida=1.5), "tokens_saida de Uso deve ser int, não float"),
    ],
)
def test_uso_invalido_e_erro_do_agente(uso, trecho):
    resultado = rodar(montar(), lambda m, c: RespostaAgente("a", (), uso))
    assert resultado.encerramento == "erro_agente"
    assert trecho in resultado.erro


def _ciclo():
    lista = []
    lista.append(lista)
    return lista


@pytest.mark.parametrize(
    ("valor", "trecho"),
    [
        ({1, 2}, "há um valor do tipo set"),
        ({(1, 2): 3}, "há uma chave que não é texto nem número"),
        (_ciclo(), "contém a si mesmo"),
        (10**5000, "há um número que o JSON não representa"),
    ],
    ids=["tipo", "chave", "ciclo", "numero"],
)
def test_erro_de_json_e_explicado_em_portugues(valor, trecho):
    def agente(mensagem, contexto):
        contexto.estado["x"] = valor
        return "tchau"

    erro = rodar(montar([TCHAU]), agente).erro
    assert erro.startswith("TypeError: o estado do agente não pode ser convertido em JSON: ")
    assert trecho in erro


@pytest.mark.parametrize("valor", [{1, 2}, object()])
def test_estado_que_nao_e_json(valor):
    def agente(mensagem, contexto):
        contexto.estado["x"] = valor
        return "tchau"

    resultado = rodar(montar([TCHAU]), agente)
    assert resultado.encerramento == "erro_agente"
    assert "JSON" in resultado.erro
    assert resultado.estado_final == {}
    assert len(resultado.turnos) == 3


def test_nan_e_infinito_ficam_marcados_sem_perder_o_resto():
    def agente(mensagem, contexto):
        contexto.estado.update(ok=1, medias=(math.nan, math.inf, -math.inf, 1.5))
        return RespostaAgente("tchau", (ChamadaFerramenta("f", {"x": math.nan}),))

    resultado = rodar(montar([TCHAU]), agente)
    assert resultado.encerramento != "erro_agente"
    assert resultado.estado_final == {
        "ok": 1,
        "medias": [
            {"$numero_nao_finito": "NaN"},
            {"$numero_nao_finito": "Infinity"},
            {"$numero_nao_finito": "-Infinity"},
            1.5,
        ],
    }
    assert resultado.turnos[1].chamadas[0].argumentos == {"x": {"$numero_nao_finito": "NaN"}}


def test_sys_exit_do_agente_vira_erro_da_conversa():
    def agente(mensagem, contexto):
        raise SystemExit(0)

    resultado = rodar(montar([TCHAU]), agente)
    assert resultado.encerramento == "erro_agente"
    assert "sys.exit(0)" in resultado.erro


def test_erro_longo_e_cortado():
    def agente(mensagem, contexto):
        raise ValueError("a" * 2000)

    erro = rodar(montar(), agente).erro
    assert len(erro) == 500
    assert erro.startswith("ValueError: a")


def test_ctrl_c_nao_e_engolido():
    def agente(mensagem, contexto):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        rodar(montar(), agente)


def test_mesma_semente_mesma_transcricao_e_aberturas_variam():
    cenario = montar([TCHAU], abertura=["a", "b", "c"])

    def agente(mensagem, contexto):
        return "tchau"

    assert rodar(cenario, agente, 7) == rodar(cenario, agente, 7)
    assert {rodar(cenario, agente, s).turnos[0].texto for s in range(30)} == {"a", "b", "c"}


def test_semente_derivada_tem_valor_fixo():
    assert derivar_semente(42, "pedido-simples") == 3045815276832985053
    assert derivar_semente(42, "outro") != derivar_semente(42, "pedido-simples")
    assert all(0 <= derivar_semente(s, "x") < 2**63 for s in range(200))


def test_transcricao_igual_em_outro_processo():
    codigo = (
        "from crivo.usuario_simulado import UsuarioRoteirizado as U\n"
        "from crivo.cenarios import Cenario\n"
        "import sys\n"
        "c = Cenario.model_validate_json(sys.argv[1])\n"
        "print([U(c, s).falar(()).texto for s in range(20)])"
    )
    cenario = montar(abertura=["a", "b", "c"])
    esperado = str([UsuarioRoteirizado(cenario, s).falar(()).texto for s in range(20)])
    for hash_seed in ("1", "2"):
        saida = subprocess.run(  # noqa: S603
            [sys.executable, "-c", codigo, cenario.model_dump_json()],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": hash_seed},
        )
        assert saida.stdout.strip() == esperado


def test_regra_nao_se_repete_e_fatos_sao_trocados_uma_vez():
    regras = [
        {"quando": ["siga"], "falas": ["moro na {fato:rua}"]},
        {"quando": ["siga"], "falas": ["{fato:eco}"]},
    ]
    resultado = rodar(montar(regras), lambda m, c: "SIGA")
    assert [t.texto for t in resultado.turnos if t.papel == "cliente"] == [
        "oi",
        "moro na Rua Fictícia, 1",
        "{fato:rua}",
        "Não consegui resolver, vou deixar para depois.",
    ]
    assert resultado.encerramento == "sem_saida"


def test_regra_encerra_como_desistiu():
    regra = {"quando": ["caro"], "falas": ["Deixa"], "encerra": "desistiu"}
    assert rodar(montar([regra]), lambda m, c: "É caro").encerramento == "desistiu"


def test_roteiro_encerra_igual_com_ou_sem_o_aviso_de_conclusao():
    def agente(mensagem, contexto):
        return "tchau"

    sem, com = (
        rodar(montar([TCHAU], **extra), agente) for extra in ({}, {"concluir_quando": ["x"]})
    )
    assert sem == com
    assert sem.encerramento == "satisfeito"
    assert len(sem.turnos) == 3


def test_limite_de_turnos_conta_respostas_do_agente():
    regras = [CONTINUA] * 10
    resultado = rodar(montar(regras, limite=3), lambda m, c: "siga")
    assert resultado.encerramento == "limite_turnos"
    assert [t.papel for t in resultado.turnos] == ["cliente", "agente"] * 3


def test_cenario_sem_roteiro():
    with pytest.raises(ErroSemRoteiro, match="teste"):
        UsuarioRoteirizado(montar(roteiro=None), 1)


class MedidorFalso:
    """Anota as chamadas e, se pedido, para na primeira do papel."""

    def __init__(self, parar_em=None):
        self.chamadas = []
        self._parar_em = parar_em

    def medir(self, papel, turno, chamada):
        if papel == self._parar_em:
            raise PararConversa("teto")
        resposta = chamada()
        self.chamadas.append((papel, turno, resposta.uso))
        return resposta


def test_medidor_envolve_cliente_e_agente_sem_mudar_a_conversa():
    medidor = MedidorFalso()
    uso = Uso("m", 1, 2)

    def agente(mensagem, contexto):
        return RespostaAgente("siga" if mensagem == "oi" else "tchau", (), uso)

    cenario = montar([CONTINUA, TCHAU])
    assert rodar(cenario, agente, medidor=medidor) == rodar(cenario, agente)
    roteiro = Uso("roteiro", 0, 0)
    assert medidor.chamadas == [
        ("simulador", 1, roteiro),
        ("agente", 1, uso),
        ("simulador", 2, roteiro),
        ("agente", 2, uso),
        ("simulador", 3, roteiro),
    ]


@pytest.mark.parametrize("papel", ["simulador", "agente"])
def test_parada_do_medidor_nao_vira_erro_do_agente(papel):
    with pytest.raises(PararConversa, match="teto"):
        rodar(montar([TCHAU]), lambda m, c: "tchau", medidor=MedidorFalso(papel))


def test_parada_no_encerramento_tambem_se_propaga():
    class Agente:
        def abrir(self, conversa_id, semente):
            return self

        def responder(self, mensagem, historico):
            return RespostaAgente("tchau")

        def encerrar(self):
            raise PararConversa("banco")

    cenario = montar([TCHAU])
    with pytest.raises(PararConversa, match="banco"):
        conversar(cenario, Agente(), UsuarioRoteirizado(cenario, 1), conversa_id="c", semente=1)


def test_fala_sem_saida_tambem_informa_uso_zero():
    medidor = MedidorFalso()
    assert rodar(montar(), lambda m, c: "nada", medidor=medidor).encerramento == "sem_saida"
    assert medidor.chamadas[-1] == ("simulador", 2, Uso("roteiro", 0, 0))


# Falhas do cliente simulado


class ClienteProgramado:
    """Diz as falas em ordem; um erro na lista é lançado."""

    def __init__(self, *itens):
        self.itens = list(itens)
        self.historicos = []

    def falar(self, historico):
        self.historicos.append(historico)
        item = self.itens.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class AgenteProgramado:
    """Conta os encerramentos e devolve o estado pedido, ou lança o erro dado."""

    def __init__(self, estado=None, resposta=None):
        self.encerramentos = 0
        self._estado = estado
        self._resposta = resposta or RespostaAgente("siga")

    def abrir(self, conversa_id, semente):
        return self

    def responder(self, mensagem, historico):
        return self._resposta

    def encerrar(self):
        self.encerramentos += 1
        if isinstance(self._estado, Exception):
            raise self._estado
        return self._estado


class MedidorContador:
    def __init__(self):
        self.papeis = []

    def medir(self, papel, turno, chamada):
        self.papeis.append((papel, turno))
        return chamada()


OI = FalaCliente("oi", "continua")
FIM = FalaCliente("valeu", "satisfeito")
INVALIDA = FalaInvalida("a fala está vazia")


def rodar_programado(*itens, agente=None, **opcoes):
    """Devolve o resultado, o cliente e os papéis medidos."""
    cliente, medidor = ClienteProgramado(*itens), MedidorContador()
    resultado = conversar(
        montar(),
        agente or AgenteProgramado(),
        cliente,
        conversa_id="c",
        semente=1,
        medidor=medidor,
        **opcoes,
    )
    return resultado, cliente, medidor.papeis


def test_fala_valida_na_terceira_tentativa_segue_a_conversa():
    resultado, cliente, medidas = rodar_programado(INVALIDA, INVALIDA, OI, INVALIDA, FIM)
    assert resultado.encerramento == "satisfeito"
    assert resultado.erro is None
    assert falas(resultado) == [("cliente", "oi"), ("agente", "siga"), ("cliente", "valeu")]
    assert medidas == [("simulador", 1)] * 3 + [("agente", 1)] + [("simulador", 2)] * 2
    assert cliente.historicos[:3] == [(), (), ()]


def test_tres_falas_invalidas_sao_erro_do_simulador():
    agente = AgenteProgramado({"itens": 1})
    resultado, cliente, medidas = rodar_programado(OI, *[INVALIDA] * 3, FIM, agente=agente)
    assert resultado.encerramento == "erro_simulador"
    assert resultado.erro == "a fala está vazia"
    assert falas(resultado) == [("cliente", "oi"), ("agente", "siga")]
    assert resultado.estado_final == {"itens": 1}
    assert agente.encerramentos == 1
    assert medidas.count(("simulador", 2)) == 3
    assert cliente.itens == [FIM]


def test_conversa_que_nao_cabe_nao_e_tentada_de_novo():
    resultado, _, medidas = rodar_programado(ConversaNaoCabe("não cabe"), FIM)
    assert (resultado.encerramento, resultado.erro) == ("erro_simulador", "não cabe")
    assert medidas == [("simulador", 1)]


def test_agente_que_falha_ao_encerrar_nao_leva_a_culpa_do_simulador():
    agente = AgenteProgramado(ValueError("depois"))
    resultado, *_ = rodar_programado(*[INVALIDA] * 3, agente=agente)
    assert (resultado.encerramento, resultado.erro) == ("erro_simulador", "a fala está vazia")


def test_erro_inesperado_do_cliente_se_propaga_na_primeira_vez():
    with pytest.raises(ZeroDivisionError):
        rodar_programado(ZeroDivisionError(), FIM)


INSTAVEL = SimuladorInstavel("fora do ar")


def test_provedor_que_nao_volta_para_a_execucao_sem_culpar_ninguem():
    esperas, agente = [], AgenteProgramado()
    with pytest.raises(SimuladorIndisponivel, match="fora do ar"):
        rodar_programado(OI, *[INSTAVEL] * 3, FIM, agente=agente, esperar=esperas.append)
    assert esperas == [1, 4]
    assert agente.encerramentos == 0


def test_provedor_que_volta_segue_a_conversa_e_a_espera_recomeca_a_cada_fala():
    esperas = []
    itens = (INSTAVEL, INSTAVEL, OI, INSTAVEL, FIM)
    resultado, *_ = rodar_programado(*itens, esperar=esperas.append)
    assert resultado.encerramento == "satisfeito"
    assert len(resultado.turnos) == 3
    assert esperas == [1, 4, 1]


def test_falhas_diferentes_somam_no_maximo_tres_tentativas():
    esperas = []
    itens = (INSTAVEL, INVALIDA, INVALIDA, FIM)
    resultado, _, medidas = rodar_programado(*itens, esperar=esperas.append)
    assert resultado.encerramento == "erro_simulador"
    assert (len(medidas), esperas) == (3, [1])


def test_provedor_indisponivel_nao_e_tentado_de_novo():
    esperas = []
    with pytest.raises(SimuladorIndisponivel, match="401"):
        rodar_programado(SimuladorIndisponivel("401"), FIM, esperar=esperas.append)
    assert esperas == []


def test_parar_durante_a_espera_impede_a_proxima_tentativa():
    parar = threading.Event()

    class Medidor(MedidorContador):
        def medir(self, papel, turno, chamada):
            if parar.is_set():
                raise PararConversa("interrompida")
            return super().medir(papel, turno, chamada)

    medidor = Medidor()
    with pytest.raises(PararConversa, match="interrompida"):
        conversar(
            montar(),
            AgenteProgramado(),
            ClienteProgramado(INSTAVEL, FIM),
            conversa_id="c",
            semente=1,
            medidor=medidor,
            esperar=lambda segundos: parar.set(),
        )
    assert len(medidor.papeis) == 1


ATENDENTE = FalaCliente("Olá! Como posso ajudar?", "continua")


def motivos(resultado):
    return [(sinal.motivo, sinal.turno) for sinal in resultado.simulador_invalido]


def test_cliente_que_sai_do_papel_e_marcado_so_quando_pedido():
    assert rodar_programado(ATENDENTE, FIM)[0].simulador_invalido is None
    marcado, *_ = rodar_programado(ATENDENTE, FIM, verificar_cliente=True)
    assert motivos(marcado) == [("fala_como_atendente", 1)]
    valido, *_ = rodar_programado(OI, FIM, verificar_cliente=True)
    assert valido.simulador_invalido == ()
    desistiu = FalaCliente("deixa", "desistiu")
    cedo, *_ = rodar_programado(OI, desistiu, verificar_cliente=True)
    assert motivos(cedo) == [("encerrou_cedo", 3)]


def test_verificacao_vale_tambem_em_erro_do_agente():
    agente = AgenteProgramado(ValueError("quebrou"))
    resultado, *_ = rodar_programado(ATENDENTE, FIM, agente=agente, verificar_cliente=True)
    assert resultado.encerramento == "erro_agente"
    assert motivos(resultado) == [("fala_como_atendente", 1)]


def test_erro_do_simulador_nao_e_verificado():
    resultado, *_ = rodar_programado(ATENDENTE, *[INVALIDA] * 3, verificar_cliente=True)
    assert resultado.encerramento == "erro_simulador"
    assert resultado.simulador_invalido is None


def test_estado_e_chamadas_nao_informados_chegam_ao_resultado():
    agente = AgenteProgramado(None, RespostaAgente("siga", None))
    resultado, *_ = rodar_programado(OI, FIM, agente=agente)
    assert resultado.estado_final is None
    assert resultado.turnos[1].chamadas is None
