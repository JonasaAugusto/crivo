import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.config_remota import (
    ConfigHttp,
    ConfigJuiz,
    ConfigOpenAI,
    ConfigSimulador,
    carregar_agente_remoto,
    carregar_juiz,
    carregar_simulador,
    de_json,
    descrever,
    para_json,
)
from crivo.llm import ParametrosLLM
from crivo.precos import carregar_precos

EXEMPLOS = Path(__file__).parents[2] / "exemplos"
SEGREDO = "sk-ficticio-123456"
HTTP = "tipo: http\nurl: http://127.0.0.1:8010/responder\n"

OPENAI = """tipo: openai
url: http://127.0.0.1:11434/v1
modelo: qwen3.5:9b
max_entrada: 3000
max_saida: 300
"""


@pytest.fixture
def ler(tmp_path):
    def _ler(texto, carregar=carregar_agente_remoto):
        caminho = tmp_path / "agente.yaml"
        caminho.write_text(texto, encoding="utf-8")
        return carregar(caminho)

    return _ler


@pytest.fixture
def recusar(ler):
    """Confere que o arquivo é recusado e devolve a mensagem."""

    def _recusar(texto, *esperados, carregar=carregar_agente_remoto):
        with pytest.raises(ErroConfiguracaoAgente) as erro:
            ler(texto, carregar)
        mensagem = str(erro.value)
        assert "agente.yaml" in mensagem
        for esperado in esperados:
            assert esperado in mensagem
        # Nem na mensagem nem nos erros encadeados, que um traceback mostraria.
        encadeado = erro.value
        while encadeado is not None:
            assert SEGREDO not in repr(encadeado)
            encadeado = encadeado.__cause__ or encadeado.__context__
        return mensagem

    return _recusar


def test_agente_http(ler):
    assert ler(HTTP) == ConfigHttp("http://127.0.0.1:8010/responder")
    com_chave = ler(HTTP + "chave_env: CRIVO_CHAVE_BOT\n")
    assert com_chave.chave_env == "CRIVO_CHAVE_BOT"


@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        ("url: http://127.0.0.1:1\n", "campo tipo: deve ser http ou openai"),
        ("tipo: grpc\nurl: http://127.0.0.1:1\n", "campo tipo"),
        ("tipo: [http]\n", "campo tipo"),
        ("tipo: http\n", "campo url: campo obrigatório ausente"),
        ("tipo: http\nurl: 8010\n", "campo url: deve ser um texto"),
        (HTTP + "metodo: GET\n", "campo metodo: campo desconhecido"),
        (HTTP + "1: x\n", "campo 1: o nome do campo precisa ser um texto"),
        ("- http\n", "a raiz precisa ser um mapa"),
        ("tipo: http\nurl: ftp://127.0.0.1/x\n", "campo url: a URL precisa começar com http"),
    ],
)
def test_arquivo_invalido_diz_o_campo(recusar, texto, esperado):
    recusar(texto, esperado)


def test_arquivo_ausente(tmp_path):
    with pytest.raises(ErroConfiguracaoAgente, match="nao-existe.yaml: o arquivo não existe"):
        carregar_agente_remoto(tmp_path / "nao-existe.yaml")


@pytest.mark.parametrize(
    "campo", ["chave", "api_key", "token", "authorization", "Authorization", "API-Key", "senha"]
)
def test_segredo_no_arquivo_e_recusado(recusar, campo):
    recusar(f"{HTTP}{campo}: {SEGREDO}\n", f"campo {campo}", "`chave_env`", "CRIVO_CHAVE_*")


@pytest.mark.parametrize(
    "texto",
    [
        f"{HTTP}chave_env: {SEGREDO}\n",
        f"{HTTP}cabecalhos: {{Authorization: {SEGREDO}}}\n",
        f"tipo: {SEGREDO}\nurl: http://127.0.0.1:1\n",
        f"tipo: http\nurl: http://bot:{SEGREDO}@127.0.0.1/x\n",
        f"tipo: http\nurl: http://127.0.0.1/x?chave={SEGREDO}\n",
        f"tipo: http\nurl: 'http://127.0.0.1/{SEGREDO} x'\n",
    ],
)
def test_segredo_no_campo_errado_nao_e_repetido(recusar, texto):
    recusar(texto)


def test_chave_so_vai_para_fora_da_maquina_por_https(ler, recusar):
    fora = "tipo: http\nurl: {}://bot.exemplo.com/x\nchave_env: CRIVO_CHAVE_BOT\n"
    recusar(fora.format("http"), "campo url", "https://")
    # A lista de servidores permitidos é conferida ao conectar, e não na leitura.
    assert ler(fora.format("https")).url == "https://bot.exemplo.com/x"


def test_agente_openai(ler):
    url = "http://127.0.0.1:11434/v1"
    assert ler(OPENAI) == ConfigOpenAI(url, ParametrosLLM("qwen3.5:9b", 3000, 300))
    completo = """contexto: 8192
temperatura: 0
raciocinio: none
campo_maximo: max_tokens
instrucoes: |
  Você é o atendente.
  Seja breve.
chave_env: CRIVO_CHAVE_BOT
"""
    assert ler(OPENAI + completo) == ConfigOpenAI(
        url,
        ParametrosLLM("qwen3.5:9b", 3000, 300, 8192, 0.0, "none", "max_tokens"),
        "Você é o atendente.\nSeja breve.\n",
        "CRIVO_CHAVE_BOT",
    )


@pytest.mark.parametrize(
    ("campo", "valor", "motivo"),
    [
        ("max_entrada", "0", "no mínimo 1"),
        ("max_saida", "3000000000", "no máximo 2147483647"),
        ("max_saida", "'300'", "número inteiro"),
        ("contexto", "true", "número inteiro"),
        ("contexto", "3299", "`max_entrada` e `max_saida`, que é 3300"),
        ("temperatura", "2.5", "no máximo 2"),
        ("temperatura", ".nan", "campo temperatura"),
        ("raciocinio", "Nenhum", "letras minúsculas"),
        ("campo_maximo", "max", "max_completion_tokens ou max_tokens"),
        ("modelo", "''", "vazio"),
        ("modelo", "'x '", "espaço"),
        ("instrucoes", "' '", "vazio"),
        ("instrucoes", '"a\\0b"', "caractere nulo"),
        ("prazo", "10", "campo desconhecido"),
    ],
)
def test_faixas_dos_parametros(recusar, campo, valor, motivo):
    linhas = [linha for linha in OPENAI.splitlines() if not linha.startswith(f"{campo}:")]
    recusar("\n".join([*linhas, f"{campo}: {valor}"]), f"campo {campo}", motivo)


def test_soma_no_limite_do_contexto_e_aceita(ler):
    assert ler(OPENAI + "contexto: 3300\n").parametros.contexto == 3300


def test_simulador(ler):
    padrao = ConfigSimulador("http://127.0.0.1:11434/v1", ParametrosLLM("qwen3.5:9b", 3000, 300))
    assert ler(OPENAI, carregar_simulador) == padrao
    assert ler(OPENAI + "prazo: 30\n", carregar_simulador).prazo == 30


@pytest.mark.parametrize(
    ("texto", "motivo"),
    [
        (HTTP, "campo tipo: deve ser openai"),
        # As instruções do cliente são do Crivo, montadas a partir do cenário.
        (OPENAI + "instrucoes: Seja breve.\n", "campo instrucoes: campo desconhecido"),
        (OPENAI + "prazo: 601\n", "campo prazo: deve ser no máximo 600"),
        (OPENAI + f"api_key: {SEGREDO}\n", "campo api_key: a chave não pode ficar no arquivo"),
    ],
)
def test_simulador_invalido(recusar, texto, motivo):
    recusar(texto, motivo, carregar=carregar_simulador)


def test_juiz(ler):
    url = "http://127.0.0.1:11434/v1"
    padrao = ConfigJuiz(url, ParametrosLLM("qwen3.5:9b", 3000, 300, temperatura=0.0))
    assert ler(OPENAI, carregar_juiz) == padrao
    assert ler(OPENAI + "prazo: 30\n", carregar_juiz).prazo == 30


@pytest.mark.parametrize(
    ("texto", "motivo"),
    [
        (HTTP, "campo tipo: deve ser openai"),
        (OPENAI + "instrucoes: Seja breve.\n", "campo instrucoes: campo desconhecido"),
        (OPENAI + "chave_env: CRIVO_CHAVE_BOT\n", "campo chave_env: campo desconhecido"),
        (OPENAI + f"api_key: {SEGREDO}\n", "campo api_key"),
        (OPENAI.replace("127.0.0.1", "192.168.0.9"), "só usa um modelo da própria máquina"),
        (OPENAI.replace("qwen3.5:9b", "qwen3.5:397b-Cloud"), "nuvem do Ollama"),
        (OPENAI + "contexto: 3299\n", "`max_entrada` e `max_saida`, que é 3300"),
    ],
)
def test_juiz_invalido(recusar, texto, motivo):
    recusar(texto, motivo, carregar=carregar_juiz)


PARAMETROS = ParametrosLLM("qwen3.5:9b", 3000, 300, raciocinio="none")
CONFIGS = [
    ConfigHttp("http://127.0.0.1:8010/responder"),
    ConfigHttp("https://bot.exemplo.com/x", "CRIVO_CHAVE_BOT"),
    ConfigOpenAI("http://127.0.0.1:1/v1", PARAMETROS, "Seja breve.", "CRIVO_CHAVE_BOT"),
    ConfigOpenAI("http://127.0.0.1:1/v1", ParametrosLLM("m", 10, 10, temperatura=0)),
    ConfigSimulador("http://127.0.0.1:1/v1", PARAMETROS, 30, "CRIVO_CHAVE_BOT"),
    ConfigJuiz("http://127.0.0.1:1/v1", PARAMETROS, 30),
]


@pytest.mark.parametrize("config", CONFIGS)
def test_json_vai_e_volta_sem_o_valor_da_chave(config, monkeypatch):
    monkeypatch.setenv("CRIVO_CHAVE_BOT", SEGREDO)
    texto = json.dumps(para_json(config))
    assert de_json(json.loads(texto)) == config
    assert SEGREDO not in texto + descrever(config)
    com_chave = getattr(config, "chave_env", None) is not None
    assert ("CRIVO_CHAVE_BOT" in texto) == com_chave


def test_forma_do_json():
    assert para_json(CONFIGS[0]) == {
        "formato": 1,
        "tipo": "http",
        "url": "http://127.0.0.1:8010/responder",
        "chave_env": None,
    }
    assert para_json(CONFIGS[4])["tipo"] == "simulador"
    assert para_json(CONFIGS[5])["tipo"] == "juiz"
    assert "chave_env" not in para_json(CONFIGS[5])


@pytest.mark.parametrize(
    "config",
    [
        ConfigHttp(f"http://x:{SEGREDO}@127.0.0.1/"),
        ConfigHttp(f"http://127.0.0.1/?chave={SEGREDO}"),
        ConfigHttp("http://127.0.0.1/", SEGREDO),
        ConfigSimulador("http://127.0.0.1/", PARAMETROS, chave_env=SEGREDO),
    ],
)
def test_segredo_em_config_montada_em_codigo_nao_vira_json(config):
    with pytest.raises(ErroConfiguracaoAgente, match="configuração gravada") as erro:
        para_json(config)
    assert SEGREDO not in str(erro.value)


@pytest.mark.parametrize("mudanca", [{"formato": 2}, {"tipo": "grpc"}, {"token": "x"}])
def test_json_gravado_invalido_e_recusado(mudanca):
    with pytest.raises(ErroConfiguracaoAgente, match="configuração gravada"):
        de_json(para_json(CONFIGS[0]) | mudanca)


def test_descricao():
    assert descrever(CONFIGS[0]) == "http http://127.0.0.1:8010/responder"
    assert descrever(CONFIGS[2]) == "openai http://127.0.0.1:1/v1 qwen3.5:9b"


def test_exemplos_carregam_e_so_usam_a_propria_maquina():
    precos = carregar_precos(EXEMPLOS / "precos-locais.yaml")
    assert all(preco.gratuito for preco in precos.modelos.values())
    leitores = {"simulador": carregar_simulador, "juiz": carregar_juiz}
    configs = {
        arquivo.stem: leitores.get(arquivo.stem.partition("-")[0], carregar_agente_remoto)(arquivo)
        for arquivo in EXEMPLOS.glob("*.yaml")
        if arquivo.stem != "precos-locais"
    }
    assert {"lanchonete-http", "lanchonete-openai", "agente-ollama", "simulador-ollama"} <= (
        configs.keys()
    )
    for config in configs.values():
        assert urlsplit(config.url).hostname == "127.0.0.1"
        assert getattr(config, "chave_env", None) is None
        if not isinstance(config, ConfigHttp):
            assert config.parametros.modelo in precos.modelos
    for nome in ("agente-ollama", "simulador-ollama"):
        parametros = configs[nome].parametros
        assert (parametros.contexto, parametros.raciocinio) == (4096, "none")


def test_os_dois_juizes_de_exemplo_so_diferem_no_modelo():
    um, outro = (
        para_json(carregar_juiz(EXEMPLOS / f"juiz-ollama-{nome}.yaml"))
        for nome in ("qwen3.5-9b", "qwen3-8b")
    )
    assert {campo for campo in um if um[campo] != outro[campo]} == {"modelo"}
    assert (um["temperatura"], um["contexto"], um["raciocinio"]) == (0, 4096, "none")
