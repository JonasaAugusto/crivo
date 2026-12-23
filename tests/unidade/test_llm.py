import pytest
from pydantic import SecretStr

from crivo.contratos import Uso
from crivo.llm import ClienteLLM, ErroLLM, ParametrosLLM, RespostaLLM, estimar_entrada
from crivo.rede import ErroRede, Politica

LOCAL = Politica()
MENSAGENS = [{"role": "system", "content": "Você é o cliente."}, {"role": "user", "content": "Oi!"}]
USO = {"prompt_tokens": 21, "completion_tokens": 5, "total_tokens": 26}


def resposta(texto="Quero uma pizza.", *, fim="stop", uso=USO, **mensagem):
    return {
        "id": "chatcmpl-1",
        "model": "qwen3.5:9b",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": texto} | mensagem,
                "finish_reason": fim,
            }
        ],
        "usage": uso,
    }


@pytest.fixture
def api(servidor_http):
    """Cria o servidor, que responde sempre o mesmo, e um cliente ligado a ele."""

    def _criar(corpo, *, base="/v1", chave=None, **parametros):
        servidor = servidor_http(lambda c: (c.ler_pedido(), c.responder(corpo)))
        padrao = {"modelo": "qwen3.5:9b", "max_entrada": 3000, "max_saida": 300}
        cliente = ClienteLLM(
            LOCAL.conferir(servidor.url + base),
            ParametrosLLM(**padrao | parametros),
            politica=LOCAL,
            prazo=5,
            chave=chave,
        )
        return servidor, cliente

    return _criar


def falhar(cliente, mensagens=MENSAGENS, **opcoes) -> ErroLLM:
    with pytest.raises(ErroLLM) as erro:
        cliente.completar(mensagens, semente=1, **opcoes)
    assert not erro.value.passageiro
    return erro.value


@pytest.mark.parametrize("base", ["/v1", "/v1/"])
def test_pedido_minimo_e_resposta(api, base):
    servidor, cliente = api(resposta(), base=base)
    assert cliente.completar(MENSAGENS, semente=7) == RespostaLLM(
        texto="Quero uma pizza.",
        uso=Uso("qwen3.5:9b", 21, 5),
        fim="stop",
        pediu_ferramenta=False,
        extensao=None,
    )
    (pedido,) = servidor.pedidos
    assert pedido.caminho == "/v1/chat/completions"
    assert "authorization" not in pedido.cabecalhos
    assert pedido.json == {
        "model": "qwen3.5:9b",
        "messages": MENSAGENS,
        "temperature": 0.7,
        "seed": 7,
        "max_completion_tokens": 300,
        "stream": False,
    }


def test_campos_opcionais_e_chave(api):
    esquema = {"type": "object", "properties": {"fala": {"type": "string"}}}
    servidor, cliente = api(
        resposta() | {"crivo": {"estado": {}}},
        chave=SecretStr("sk-teste"),
        temperatura=0,
        raciocinio="none",
        campo_maximo="max_tokens",
    )
    recebida = cliente.completar(MENSAGENS, semente=2**40 + 5, esquema=esquema)
    assert recebida.extensao == {"estado": {}}
    (pedido,) = servidor.pedidos
    assert pedido.cabecalhos["authorization"] == "Bearer sk-teste"
    assert "sk-teste" not in repr(vars(cliente))
    assert pedido.json == {
        "model": "qwen3.5:9b",
        "messages": MENSAGENS,
        "temperature": 0,
        "seed": 5,
        "max_tokens": 300,
        "stream": False,
        "reasoning_effort": "none",
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "resposta", "strict": True, "schema": esquema},
        },
    }


@pytest.mark.parametrize("semente", [-1, 2**31, 2**63 - 1])
def test_semente_cabe_em_31_bits(api, semente):
    servidor, cliente = api(resposta())
    cliente.completar(MENSAGENS, semente=semente)
    assert 0 <= servidor.pedidos[0].json["seed"] < 2**31


@pytest.mark.parametrize(
    ("uso", "esperado"),
    [
        (None, (None, None)),
        ({}, (None, None)),
        ([1], (None, None)),
        ({"prompt_tokens": 21}, (21, None)),
        ({"prompt_tokens": 21, "completion_tokens": 0}, (21, 0)),
        ({"prompt_tokens": True, "completion_tokens": "5"}, (None, None)),
        ({"prompt_tokens": 21.5, "completion_tokens": -1}, (None, None)),
        ({"prompt_tokens": 2**31}, (None, None)),
    ],
)
def test_uso_que_falta_nao_vira_zero(api, uso, esperado):
    _, cliente = api(resposta(uso=uso))
    assert cliente.completar(MENSAGENS, semente=1).uso == Uso("qwen3.5:9b", *esperado)


def test_modelo_nao_informado(api):
    corpo = resposta()
    del corpo["model"], corpo["usage"]
    _, cliente = api(corpo)
    assert cliente.completar(MENSAGENS, semente=1).uso == Uso()


@pytest.mark.parametrize("texto", [None, "", " \n"])
def test_resposta_vazia_e_erro_com_o_uso(api, texto):
    _, cliente = api(resposta(texto))
    erro = falhar(cliente)
    assert "vazia" in str(erro) and erro.uso == Uso("qwen3.5:9b", 21, 5)


@pytest.mark.parametrize("texto", ["", "Quero uma pi"])
def test_resposta_cortada_sugere_o_que_mudar(api, texto):
    _, cliente = api(resposta(texto, fim="length"))
    erro = falhar(cliente)
    assert "raciocinio: none" in str(erro) and "max_saida" in str(erro)
    assert erro.uso == Uso("qwen3.5:9b", 21, 5)


@pytest.mark.parametrize(
    "corpo",
    [
        None,
        [],
        "texto",
        {},
        {"choices": []},
        {"choices": {}},
        {"choices": [None]},
        {"choices": [{"message": None}]},
        {"choices": [{"message": "oi"}]},
        resposta(["partes"]),
        resposta(fim=3),
    ],
)
def test_formato_inesperado(api, corpo):
    _, cliente = api(corpo)
    assert "formato" in str(falhar(cliente))


def test_formato_inesperado_ainda_informa_o_uso(api):
    _, cliente = api(resposta() | {"choices": []})
    assert falhar(cliente).uso == Uso("qwen3.5:9b", 21, 5)


@pytest.mark.parametrize(
    "extra",
    [
        {"tool_calls": [{"function": {"name": "x", "arguments": "{não é JSON"}}]},
        {"function_call": {"name": "x", "arguments": "{não é JSON"}},
    ],
)
def test_pedido_de_ferramenta_e_so_sinalizado(api, extra):
    _, cliente = api(resposta(None, fim="tool_calls", **extra))
    recebida = cliente.completar(MENSAGENS, semente=1)
    assert recebida.pediu_ferramenta and recebida.texto == "" and recebida.fim == "tool_calls"


def test_falha_de_rede_chega_como_erro_de_rede(servidor_http):
    servidor = servidor_http(lambda c: (c.ler_pedido(), c.responder({}, status=503)))
    parametros = ParametrosLLM("m", max_entrada=100, max_saida=100)
    cliente = ClienteLLM(LOCAL.conferir(servidor.url), parametros, politica=LOCAL, prazo=5)
    with pytest.raises(ErroRede) as erro:
        cliente.completar(MENSAGENS, semente=1)
    assert erro.value.passageiro and servidor.conexoes == 1


def test_estimativa_conta_bytes_mensagens_e_esquema():
    assert estimar_entrada([]) == 0
    assert estimar_entrada([{"role": "user", "content": "12345"}]) == 2 + 8
    assert estimar_entrada([{"role": "user", "content": "ação"}]) == 3 + 8  # 6 bytes
    assert estimar_entrada([{"role": "user", "content": "\ud83c"}] * 2) == 1 + 16
    assert estimar_entrada([], {"a": "é"}) == 5  # {"a": "é"} tem 11 bytes


@pytest.mark.parametrize(
    ("limites", "motivo"),
    [
        ({"max_entrada": 107}, "`max_entrada`, que é 107"),
        ({"max_entrada": 108, "max_saida": 93, "contexto": 200}, "`contexto`, que é 200"),
        ({"max_entrada": 108, "max_saida": 92, "contexto": 200}, None),
    ],
)
def test_conversa_grande_demais_nao_e_enviada(api, limites, motivo):
    servidor, cliente = api(resposta(), **limites)
    mensagens = [{"role": "user", "content": "a" * 250}]  # 100 + 8 tokens estimados
    if motivo is None:
        cliente.completar(mensagens, semente=1)
        assert servidor.conexoes == 1
        return
    erro = falhar(cliente, mensagens)
    assert motivo in str(erro) and erro.uso is None
    assert servidor.conexoes == 0


def test_corte_silencioso_do_ollama_e_percebido(api):
    # Medido no Ollama 0.40.2: 30 mil palavras voltaram com status 200 e 2050 tokens lidos.
    uso = {"prompt_tokens": 2050, "completion_tokens": 12, "total_tokens": 2062}
    _, cliente = api(resposta(uso=uso), max_entrada=120_000, contexto=131_072)
    longas = [MENSAGENS[0], {"role": "user", "content": "pizza " * 30_000}]
    erro = falhar(cliente, longas)
    assert "cortou a conversa" in str(erro) and "contexto" in str(erro)
    assert erro.uso == Uso("qwen3.5:9b", 2050, 12)


def test_corte_e_percebido_a_partir_de_um_oitavo(api):
    mensagens = [{"role": "user", "content": "a" * 1980}]  # 792 + 8 tokens estimados
    _, cliente = api(resposta(uso={"prompt_tokens": 100}))
    assert cliente.completar(mensagens, semente=1).uso.tokens_entrada == 100
    _, cliente = api(resposta(uso={"prompt_tokens": 99}))
    assert "cortou" in str(falhar(cliente, mensagens))
