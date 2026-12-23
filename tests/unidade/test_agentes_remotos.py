import threading
import time

import pytest

from crivo.adaptadores import ErroConfiguracaoAgente, ErroDoAgente
from crivo.agentes_remotos import (
    LIMITE_NIVEIS,
    LIMITE_TEXTO,
    AgenteHttp,
    AgenteOpenAI,
    criar_agente_remoto,
)
from crivo.config_remota import ConfigHttp, ConfigOpenAI
from crivo.contratos import ChamadaFerramenta, RespostaAgente, Turno, Uso
from crivo.llm import ParametrosLLM
from crivo.rede import Politica

LOCAL = Politica()
SEMENTE = 2**62 + 1  # um float a arredondaria
HISTORICO = (Turno("cliente", "Oi"), Turno("agente", "Olá!"))
CORPO = "conteudo-do-corpo"  # não pode aparecer em nenhum erro


def sempre(corpo, **opcoes):
    return lambda c: (c.ler_pedido(), c.responder(corpo, **opcoes))


def em_ordem(*corpos):
    fila = iter(corpos)
    return lambda c: (c.ler_pedido(), c.responder(next(fila)))


@pytest.fixture
def http(servidor_http):
    def _criar(atender, *, tempo_turno=5, chave=None):
        servidor = servidor_http(atender)
        config = ConfigHttp(f"{servidor.url}/responder")
        agente = AgenteHttp(config, politica=LOCAL, tempo_turno=tempo_turno, chave=chave)
        return servidor, agente

    return _criar


def falhar(sessao) -> str:
    with pytest.raises(ErroDoAgente) as erro:
        sessao.responder("Oi", ())
    mensagem = str(erro.value)
    assert CORPO not in mensagem
    assert len(mensagem) < 200
    return mensagem


def test_http_segue_o_protocolo(http):
    primeira = {"texto": "Olá!", "chamadas": [], "estado": {"n": 1}}
    segunda = {
        "texto": "Anotado.",
        "chamadas": [{"nome": "adicionar", "argumentos": {"item": "batata"}}],
        "estado": {"n": 2},
        "uso": {"modelo": "m", "tokens_entrada": 7, "tokens_saida": 3},
        "campo_futuro": True,
    }
    servidor, agente = http(em_ordem(primeira, segunda))
    sessao = agente.abrir("exec:1:1", SEMENTE)
    assert sessao.responder("Oi", ()) == RespostaAgente("Olá!", ())
    assert sessao.responder("Uma batata", HISTORICO) == RespostaAgente(
        "Anotado.", (ChamadaFerramenta("adicionar", {"item": "batata"}),), Uso("m", 7, 3)
    )
    assert sessao.encerrar() == {"n": 2}
    assert [pedido.caminho for pedido in servidor.pedidos] == ["/responder"] * 2
    assert servidor.pedidos[1].json == {
        "versao": 1,
        "conversa_id": "exec:1:1",
        "semente": str(SEMENTE),
        "turno": 2,
        "mensagem": "Uma batata",
        "historico": [{"papel": "cliente", "texto": "Oi"}, {"papel": "agente", "texto": "Olá!"}],
    }


@pytest.mark.parametrize("nulos", [{}, {"chamadas": None, "estado": None, "uso": None}])
def test_http_omissoes_viram_nao_informado(http, nulos):
    _, agente = http(sempre({"texto": "Olá!"} | nulos))
    sessao = agente.abrir("c", 1)
    assert sessao.responder("Oi", ()) == RespostaAgente("Olá!", None, None)
    assert sessao.encerrar() is None


def test_http_vale_o_ultimo_estado_informado(http):
    _, agente = http(em_ordem({"texto": "a", "estado": {"n": 1}}, {"texto": "b"}))
    sessao = agente.abrir("c", 1)
    sessao.responder("Oi", ())
    sessao.responder("Oi", HISTORICO)
    assert sessao.encerrar() == {"n": 1}


def aninhar(niveis):
    valor = {}
    for _ in range(niveis - 1):
        valor = {"x": valor}
    return valor


@pytest.mark.parametrize(
    ("corpo", "motivo"),
    [
        ([CORPO], "objeto JSON"),
        ({}, "`texto`"),
        ({"texto": [CORPO]}, "`texto`"),
        ({"texto": CORPO * LIMITE_TEXTO}, "20000 caracteres"),
        ({"texto": "a", "estado": [CORPO]}, "`estado`"),
        ({"texto": "a", "estado": aninhar(LIMITE_NIVEIS + 1)}, "50 níveis"),
        ({"texto": "a", "chamadas": {CORPO: 1}}, "`chamadas`"),
        ({"texto": "a", "chamadas": [CORPO]}, "`nome`"),
        ({"texto": "a", "chamadas": [{"nome": CORPO}]}, "`argumentos`"),
        ({"texto": "a", "chamadas": [{"nome": 1, "argumentos": {}}]}, "`nome`"),
        (
            {"texto": "a", "chamadas": [{"nome": CORPO, "argumentos": aninhar(900)}]},
            "50 níveis",
        ),
        ({"texto": "a", "uso": CORPO}, "`uso`"),
        ({"texto": "a", "uso": {"modelo": 1}}, "modelo"),
        ({"texto": "a", "uso": {"modelo": CORPO * 20}}, "200 caracteres"),
        ({"texto": "a", "uso": {"tokens_entrada": "7"}}, "tokens_entrada"),
        ({"texto": "a", "uso": {"tokens_saida": -1}}, "tokens_saida"),
        ({"texto": "a", "uso": {"tokens_saida": True}}, "tokens_saida"),
        (CORPO.encode(), "JSON válido"),
    ],
)
def test_http_resposta_invalida_vira_erro_curto(http, corpo, motivo):
    servidor, agente = http(sempre(corpo))
    sessao = agente.abrir("c", 1)
    assert motivo in falhar(sessao)
    assert sessao.encerrar() is None
    assert len(servidor.pedidos) == 1


def test_http_limites_exatos_sao_aceitos(http):
    corpo = {"texto": "x" * LIMITE_TEXTO, "estado": aninhar(LIMITE_NIVEIS)}
    _, agente = http(sempre(corpo))
    sessao = agente.abrir("c", 1)
    assert len(sessao.responder("Oi", ()).texto) == LIMITE_TEXTO
    assert sessao.encerrar() == corpo["estado"]


@pytest.mark.parametrize("status", [302, 400, 401, 429, 500, 503])
def test_falha_nunca_e_repetida(http, status):
    destino = {"Location": f"http://127.0.0.1:1/{CORPO}"}
    servidor, agente = http(sempre({"erro": CORPO}, status=status, cabecalhos=destino))
    assert str(status) in falhar(agente.abrir("c", 1))
    assert servidor.conexoes == 1


def test_prazo_do_turno(http):
    servidor, agente = http(lambda c: (c.ler_pedido(), c.esperar_fim()), tempo_turno=0.5)
    inicio = time.monotonic()
    assert "0.5 s" in falhar(agente.abrir("c", 1))
    assert time.monotonic() - inicio < 1.5
    assert servidor.conexoes == 1


def test_iniciar_so_abre_a_conexao(http):
    servidor, agente = http(lambda c: c.esperar_fim())
    agente.iniciar()
    assert servidor.pedidos == []


def test_iniciar_com_servidor_desligado_mostra_a_url(servidor_http):
    servidor = servidor_http(lambda c: None)
    servidor.encerrar()
    url = f"{servidor.url}/responder"
    agente = AgenteHttp(ConfigHttp(url), politica=LOCAL, tempo_turno=5, chave=None)
    with pytest.raises(ErroConfiguracaoAgente, match="não foi possível conectar") as erro:
        agente.iniciar()
    assert url in str(erro.value)


def test_iniciar_recusa_host_fora_da_lista_antes_de_conectar(monkeypatch):
    def proibido(*_, **__):
        raise AssertionError("não devia usar a rede")

    monkeypatch.setattr("socket.getaddrinfo", proibido)
    monkeypatch.setattr("socket.socket", proibido)
    config = ConfigHttp("https://bot.exemplo.com/x")
    agente = AgenteHttp(config, politica=LOCAL, tempo_turno=5, chave=None)
    with pytest.raises(ErroConfiguracaoAgente, match="não está na lista"):
        agente.iniciar()


def test_matar_de_outra_thread_solta_quem_espera_e_vale_para_sempre(http):
    preso = threading.Event()
    servidor, agente = http(
        lambda c: (c.ler_pedido(), preso.set(), c.esperar_fim()), tempo_turno=30
    )
    sessao = agente.abrir("c", 1)
    erros = []
    thread = threading.Thread(target=lambda: erros.append(falhar(sessao)))
    thread.start()
    assert preso.wait(5)
    inicio = time.monotonic()
    agente.matar()
    thread.join(5)
    assert time.monotonic() - inicio < 1
    assert "interrompido" in erros[0]
    assert "interrompido" in falhar(agente.abrir("d", 1))
    agente.fechar()
    assert servidor.conexoes == 1


@pytest.fixture
def openai(servidor_http):
    def _criar(atender, *, instrucoes=None, tempo_turno=5, chave=None):
        servidor = servidor_http(atender)
        parametros = ParametrosLLM("modelo-local", 3000, 300)
        config = ConfigOpenAI(f"{servidor.url}/v1", parametros, instrucoes)
        agente = AgenteOpenAI(config, politica=LOCAL, tempo_turno=tempo_turno, chave=chave)
        return servidor, agente

    return _criar


def completar(texto="Olá!", *, entrada=50, mensagem=None, **extras):
    return {
        "model": "modelo-local",
        "choices": [{"message": {"content": texto} | (mensagem or {}), "finish_reason": "stop"}],
        "usage": {"prompt_tokens": entrada, "completion_tokens": 4},
    } | extras


def test_openai_envia_os_papeis_e_nenhuma_ferramenta(openai):
    servidor, agente = openai(sempre(completar()), instrucoes="Seja breve.")
    sessao = agente.abrir("c", 9)
    resposta = sessao.responder("Uma batata", HISTORICO)
    assert resposta == RespostaAgente("Olá!", None, Uso("modelo-local", 50, 4))
    assert sessao.encerrar() is None
    (pedido,) = servidor.pedidos
    assert pedido.caminho == "/v1/chat/completions"
    assert pedido.json["messages"] == [
        {"role": "system", "content": "Seja breve."},
        {"role": "user", "content": "Oi"},
        {"role": "assistant", "content": "Olá!"},
        {"role": "user", "content": "Uma batata"},
    ]
    assert pedido.json["seed"] == 9
    assert "tools" not in pedido.json


def test_openai_sem_instrucoes_nao_manda_system(openai):
    servidor, agente = openai(sempre(completar()))
    agente.abrir("c", 1).responder("Oi", ())
    assert servidor.pedidos[0].json["messages"] == [{"role": "user", "content": "Oi"}]


def test_openai_campo_crivo_informa_chamadas_e_estado(openai):
    crivo = {"chamadas": [{"nome": "adicionar", "argumentos": {}}], "estado": {"n": 1}}
    _, agente = openai(sempre(completar(crivo=crivo)))
    sessao = agente.abrir("c", 1)
    assert sessao.responder("Oi", ()).chamadas == (ChamadaFerramenta("adicionar", {}),)
    assert sessao.encerrar() == {"n": 1}


FERRAMENTA = [{"id": "1", "type": "function", "function": {"name": CORPO, "arguments": "{}"}}]


@pytest.mark.parametrize(
    ("corpo", "motivo"),
    [
        (completar(None, mensagem={"tool_calls": FERRAMENTA}), "não executa ferramentas"),
        (completar(CORPO, mensagem={"tool_calls": FERRAMENTA}), "não executa ferramentas"),
        (completar(crivo=[CORPO]), "`crivo`"),
        (completar(crivo={"chamadas": CORPO}), "`chamadas`"),
        (completar(crivo={"estado": CORPO}), "`estado`"),
        (completar(CORPO * LIMITE_TEXTO), "20000 caracteres"),
        (completar(model=CORPO * 20), "200 caracteres"),
        (completar(""), "vazia"),
        ({"choices": CORPO}, "formato"),
    ],
)
def test_openai_resposta_invalida_vira_erro_curto(openai, corpo, motivo):
    servidor, agente = openai(sempre(corpo))
    assert motivo in falhar(agente.abrir("c", 1))
    assert servidor.conexoes == 1


def test_openai_codigo_de_erro_nao_e_repetido(openai):
    servidor, agente = openai(sempre({"error": CORPO}, status=503))
    assert "503" in falhar(agente.abrir("c", 1))
    assert servidor.conexoes == 1


def test_openai_entrada_que_diminui_e_erro_na_mesma_conversa(openai):
    contagens = (completar(entrada=n) for n in (80, 80, 79, 60))
    _, agente = openai(em_ordem(*contagens))
    sessao = agente.abrir("c", 1)
    sessao.responder("Oi", ())
    sessao.responder("Oi", ())
    assert "cortou o início" in falhar(sessao)
    agente.abrir("outra", 1).responder("Oi", ())


def test_openai_sem_contagem_nao_acusa_corte(openai):
    contagens = (completar(entrada=80), completar(usage=None), completar(entrada=90))
    _, agente = openai(em_ordem(*contagens))
    sessao = agente.abrir("c", 1)
    respostas = [sessao.responder("Oi", ()) for _ in range(3)]
    assert [resposta.uso.tokens_entrada for resposta in respostas] == [80, None, 90]


def test_openai_matar_solta_quem_espera(openai):
    _, agente = openai(lambda c: (c.ler_pedido(), c.esperar_fim()), tempo_turno=30)
    sessao = agente.abrir("c", 1)
    corte = threading.Timer(0.3, agente.matar)
    corte.start()
    inicio = time.monotonic()
    assert "interrompido" in falhar(sessao)
    assert time.monotonic() - inicio < 1.3
    corte.join()


CHAVE = "sk-ficticia-0123456789"
CONFIGS_COM_CHAVE = {
    "http": lambda url: ConfigHttp(url, "CRIVO_CHAVE_TESTE"),
    "openai": lambda url: ConfigOpenAI(
        url, ParametrosLLM("modelo-local", 3000, 300), chave_env="CRIVO_CHAVE_TESTE"
    ),
}


@pytest.mark.parametrize("tipo", CONFIGS_COM_CHAVE)
def test_chave_vai_no_cabecalho_e_o_eco_dela_e_mascarado(servidor_http, monkeypatch, tipo):
    monkeypatch.setenv("CRIVO_CHAVE_TESTE", CHAVE)
    eco = {"chamadas": [{"nome": CHAVE, "argumentos": {CHAVE: CHAVE}}], "estado": {CHAVE: [CHAVE]}}
    uso = {"modelo": CHAVE, "tokens_entrada": 50, "tokens_saida": 1}
    corpo = completar(CHAVE, crivo=eco, model=CHAVE, uso=uso) | {"texto": CHAVE} | eco
    servidor = servidor_http(sempre(corpo))
    config = CONFIGS_COM_CHAVE[tipo](servidor.url)
    agente = criar_agente_remoto(config, politica=LOCAL, tempo_turno=5)
    sessao = agente.abrir("c", 1)
    resposta = sessao.responder("Oi", ())
    assert servidor.pedidos[0].cabecalhos["authorization"] == f"Bearer {CHAVE}"
    assert resposta.texto == resposta.uso.modelo == "[CHAVE]"
    assert CHAVE not in f"{resposta} {sessao.encerrar()} {agente!r} {vars(agente)}"


@pytest.mark.parametrize("tipo", CONFIGS_COM_CHAVE)
def test_chave_ausente_e_avisada_ao_criar(monkeypatch, tmp_path, tipo):
    monkeypatch.chdir(tmp_path)  # sem .env
    monkeypatch.delenv("CRIVO_CHAVE_TESTE", raising=False)
    config = CONFIGS_COM_CHAVE[tipo]("http://127.0.0.1:1")
    with pytest.raises(ErroConfiguracaoAgente, match="CRIVO_CHAVE_TESTE não está definida"):
        criar_agente_remoto(config, politica=LOCAL, tempo_turno=5)


def test_sem_chave_configurada_nada_e_enviado(http):
    servidor, _ = http(sempre({"texto": "Olá!"}))
    agente = criar_agente_remoto(ConfigHttp(servidor.url), politica=LOCAL, tempo_turno=5)
    agente.abrir("c", 1).responder("Oi", ())
    assert "authorization" not in servidor.pedidos[0].cabecalhos
