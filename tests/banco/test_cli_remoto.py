"""Agentes remotos, cliente por LLM e leitura, pelo comando, contra servidores locais."""

import json
import re
import shutil
import socket
import threading
from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from crivo.avisos import AVISO, AVISO_LLM, AVISO_ROTEIRO
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import Conversa
from crivo.cli import _conferir_segredo, app
from crivo.cli_ptbr import executar_app
from crivo.demo.servidor import criar_servidor

RAIZ = Path(__file__).parents[2]
CENARIOS = RAIZ / "cenarios" / "lanchonete"
SIMPLES = CENARIOS / "pedido-simples.yaml"
CHAVE, VARIAVEL = "sk-ficticia-0123456789", "CRIVO_CHAVE_TESTE"
PRECOS = """
moeda: BRL
modelos:
  lanchonete-ficticia: {entrada_por_milhao: 0, saida_por_milhao: 0}
  livre: {entrada_por_milhao: 0, saida_por_milhao: 0}
  pago: {entrada_por_milhao: 1.5, saida_por_milhao: 2}
"""


@pytest.fixture(scope="module")
def vinte(tmp_path_factory):
    """Pasta com 20 cenários: aqui o assunto é o comando, e não o conjunto."""
    pasta = tmp_path_factory.mktemp("vinte")
    for arquivo in sorted(CENARIOS.glob("*.yaml"))[:20]:
        shutil.copy(arquivo, pasta)
    return pasta


@pytest.fixture(autouse=True)
def precos(tmp_path):
    (tmp_path / "precos.yaml").write_text(PRECOS, encoding="utf-8")


@pytest.fixture(scope="module")
def lanchonete():
    """Porta da lanchonete servida por HTTP e pela API da OpenAI."""
    servidor = criar_servidor(0)
    thread = threading.Thread(target=servidor.serve_forever, args=(0.05,))
    thread.start()
    yield servidor.server_port
    servidor.shutdown()
    thread.join()
    servidor.server_close()


@pytest.fixture
def exemplo(tmp_path, lanchonete):
    """Copia um arquivo de `exemplos/`, trocando só a porta."""

    def _exemplo(nome: str) -> str:
        original = (RAIZ / "exemplos" / nome).read_text(encoding="utf-8")
        assert original.count(":8010/") == 1
        copia = original.replace(":8010/", f":{lanchonete}/")
        (tmp_path / nome).write_text(copia, encoding="utf-8")
        return nome

    return _exemplo


@pytest.fixture
def yaml(tmp_path):
    """Grava uma configuração; a de API da OpenAI já vem com modelo e máximos."""

    def _yaml(nome: str, tipo: str, url: str, **campos) -> str:
        if tipo == "openai":
            campos = {"modelo": "livre", "max_entrada": 12000, "max_saida": 500} | campos
            campos.setdefault("contexto", campos["max_entrada"] + campos["max_saida"])
        linhas = [f"{campo}: {valor}\n" for campo, valor in campos.items()]
        conteudo = f"tipo: {tipo}\nurl: {url}\n{''.join(linhas)}"
        (tmp_path / nome).write_text(conteudo, encoding="utf-8")
        return nome

    return _yaml


@pytest.fixture
def aqui(banco_url, monkeypatch, capsys, tmp_path):
    """Chama o comando neste processo, que é mais rápido. Devolve código, saída e erro."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRIVO_BANCO_URL", banco_url)

    def _aqui(*argumentos: object) -> tuple[int, str, str]:
        codigo = executar_app(app, [*map(str, argumentos)])
        return codigo, *capsys.readouterr()

    return _aqui


@pytest.fixture
def recusado(aqui, motor):
    """`rodar` precisa sair com 2, sem mostrar execução nem mudar o banco."""

    def _recusado(*opcoes: object) -> str:
        antes = tudo_que_esta_gravado(motor)
        codigo, saida, erro = aqui("rodar", SIMPLES, "--precos", "precos.yaml", *opcoes)
        assert (codigo, saida) == (2, ""), erro
        assert tudo_que_esta_gravado(motor) == antes
        return erro

    return _recusado


def tudo_que_esta_gravado(motor) -> str:
    """Todas as colunas de todas as tabelas."""
    with motor.connect() as conexao:
        return "\n".join(
            linha
            for tabela in sorted(inspect(motor).get_table_names())
            for linha in conexao.scalars(text(f'SELECT t::text FROM "{tabela}" t ORDER BY 1'))  # noqa: S608
        )


def saiu(processo, codigo: int = 0) -> str:
    assert processo.returncode == codigo, processo.stdout + processo.stderr
    assert "Traceback" not in processo.stderr
    return processo.stdout


def id_em(saida: str) -> str:
    return re.search(r"^Execução: (\S+)$", saida, re.M)[1]


def ler(conexao):
    """O pedido, ou None quando o Crivo só conferiu se há quem escute."""
    try:
        return conexao.ler_pedido()
    except ValueError:
        return None


def fala(mensagem: str, estado: str = "continua") -> dict:
    """Resposta da API com a fala do cliente. Não informa o uso."""
    conteudo = json.dumps({"mensagem": mensagem, "estado": estado})
    return {"model": "livre", "choices": [{"message": {"content": conteudo}}]}


@pytest.fixture
def llm(servidor_http):
    """LLM falso: `responder` recebe o pedido e devolve o corpo da resposta."""

    def _llm(responder=lambda pedido: fala("Quero dois x-salada.", "desistiu")):
        def atender(conexao):
            if pedido := ler(conexao):
                conexao.responder(responder(pedido))

        return servidor_http(atender)

    return _llm


def test_trocar_o_arquivo_troca_o_adaptador_e_nao_os_vereditos(
    crivo, banco_proprio, exemplo, vinte
):
    agentes = {
        "crivo.demo.lanchonete:responder": AVISO,
        exemplo("lanchonete-http.yaml"): AVISO,
        exemplo("lanchonete-openai.yaml"): AVISO_ROTEIRO,
    }
    motor = criar_motor(banco_proprio)
    resultados = []
    for agente, aviso in agentes.items():
        opcoes = ("--agente", agente, "--precos", "precos.yaml")
        saida = saiu(crivo("rodar", vinte, *opcoes, url=banco_proprio))
        assert "Conversas: 20 de 20" in saida
        assert saida.endswith(f"\n\n{aviso}\n")
        with Session(motor) as sessao:
            consulta = select(Conversa).where(Conversa.execucao_id == id_em(saida))
            resultados.append(
                [
                    (
                        [(t.papel, t.texto, t.chamadas) for t in c.turnos],
                        [(v.criterio_id, v.resultado, v.evidencia) for v in c.vereditos],
                    )
                    for c in sessao.scalars(consulta.order_by(Conversa.ordem))
                ]
            )
    motor.dispose()
    assert len(resultados[0]) == 20
    assert resultados[0] == resultados[1] == resultados[2]


def test_compara_arquivo_com_funcao(aqui, exemplo):
    lados = ("--agente", exemplo("lanchonete-openai.yaml"), "--agente-b", "meu.yaml")
    shutil.copy(exemplo("lanchonete-http.yaml"), "meu.yaml")
    # Iguais aos do arquivo, os valores são aceitos; no lado B, valem como sempre.
    declarado = ("--modelo", "lanchonete-ficticia", "--max-entrada", 30000, "--max-saida", 1000)
    codigo, saida, erro = aqui(
        "rodar", SIMPLES, *lados, *declarado, "--precos", "precos.yaml", "--teto", 1
    )
    assert codigo == 0, erro
    assert saida.splitlines()[1] == "Conversas a fazer: 2. Teto de gasto: BRL 1,0000."
    assert "Pares completos: 1 de 1" in saida
    assert "Versão A: openai http://127.0.0.1:" in saida
    assert "Versão B: http http://127.0.0.1:" in saida
    assert "custo não informado" in saida


@pytest.mark.parametrize(
    ("opcoes", "trecho"),
    [
        (["--modelo", "livre"], "--modelo é livre, mas em a.yaml o campo modelo é pago"),
        (["--max-entrada", 9], "--max-entrada é 9, mas em a.yaml o campo max_entrada é 12000"),
        (["--max-saida", 9], "--max-saida é 9, mas em a.yaml o campo max_saida é 500"),
        (
            ["--agente-b", "a.yaml", "--modelo-b", "livre"],
            "--modelo-b é livre, mas em a.yaml o campo modelo é pago",
        ),
    ],
)
def test_opcao_diferente_do_arquivo_e_recusada(recusado, yaml, opcoes, trecho):
    yaml("a.yaml", "openai", "http://127.0.0.1:1/v1", modelo="pago")
    assert trecho in recusado("--agente", "a.yaml", *opcoes)


@pytest.fixture
def sem_dns(monkeypatch):
    """Falha se um servidor recusado for procurado. O do banco pode ter nome, como no Docker."""
    procurar = socket.getaddrinfo

    def vigiar(host, *args, **kwargs):
        if "exemplo.com" in str(host):
            pytest.fail("consultou o DNS")
        return procurar(host, *args, **kwargs)

    monkeypatch.setattr("socket.getaddrinfo", vigiar)


@pytest.mark.parametrize("tipo", ["http", "openai"])
def test_agente_fora_da_lista_nao_recebe_conexao(recusado, yaml, servidor_http, sem_dns, tipo):
    vigiado = servidor_http(lambda conexao: None)
    local = yaml("local.yaml", "http", vigiado.url)
    fora = yaml("fora.yaml", tipo, f"http://bot.exemplo.com:{vigiado.porta}")
    for lados in (["--agente", fora], ["--agente", local, "--agente-b", fora]):
        erro = recusado(*lados)
        assert f"bot.exemplo.com:{vigiado.porta} não está na lista" in erro
        assert "CRIVO_HOSTS_PERMITIDOS" in erro
    assert vigiado.conexoes == 0


def test_simulador_fora_da_lista_nao_recebe_conexao(recusado, yaml, servidor_http, sem_dns):
    vigiado = servidor_http(lambda conexao: None)
    local = yaml("local.yaml", "http", vigiado.url)
    fora = yaml("fora.yaml", "openai", f"http://llm.exemplo.com:{vigiado.porta}/v1")
    erro = recusado("--agente", local, "--simulador", fora)
    assert f"llm.exemplo.com:{vigiado.porta} não está na lista" in erro
    assert "CRIVO_HOSTS_PERMITIDOS" in erro
    assert vigiado.conexoes == 0


def test_lista_de_servidores_mal_escrita_e_explicada(recusado, monkeypatch):
    monkeypatch.setenv("CRIVO_HOSTS_PERMITIDOS", "https://bot.exemplo.com")
    assert "o item 1 de CRIVO_HOSTS_PERMITIDOS" in recusado()


def test_redirecionamento_nao_e_seguido(aqui, yaml, servidor_http):
    destino = servidor_http(lambda conexao: None)

    def redirecionar(conexao):
        if ler(conexao):
            conexao.responder({}, status=307, cabecalhos={"Location": destino.url})

    agente = yaml("a.yaml", "http", servidor_http(redirecionar).url)
    codigo, saida, _ = aqui("rodar", SIMPLES, "--agente", agente)
    assert codigo == 0
    assert "encerramento: erro_agente" in saida
    assert destino.conexoes == 0


def test_falta_de_chave_ou_de_preco_diz_o_que_preencher(recusado, yaml, lanchonete, monkeypatch):
    monkeypatch.delenv(VARIAVEL, raising=False)
    base = f"http://127.0.0.1:{lanchonete}"
    sem_chave = yaml("a.yaml", "http", f"{base}/responder", chave_env=VARIAVEL)
    assert f"{VARIAVEL} não está definida" in recusado("--agente", sem_chave)
    sem_preco = yaml("b.yaml", "openai", f"{base}/v1", modelo="novo")
    erro = recusado("--agente", sem_preco)
    assert "O modelo novo não tem preço cadastrado. Inclua" in erro
    assert "precos.yaml" in erro
    erro = recusado("--simulador", sem_preco)
    assert "O modelo novo não tem preço cadastrado. Inclua o modelo do cliente simulado" in erro


def test_cliente_por_llm_termina_com_a_taxa_e_o_aviso_dele(
    crivo, banco_proprio, exemplo, yaml, llm, monkeypatch, vinte
):
    monkeypatch.setenv(VARIAVEL, CHAVE)

    def responder(pedido):
        if len(pedido.json["messages"]) <= 2:
            return fala("Quero dois x-salada.")
        return fala("Posso ajudar com mais alguma coisa?", "desistiu") | {"model": CHAVE}

    servidor = llm(responder)
    simulador = yaml("s.yaml", "openai", f"{servidor.url}/v1", chave_env=VARIAVEL)
    agente = exemplo("lanchonete-http.yaml")
    opcoes = ("--agente", agente, "--simulador", simulador, "--precos", "precos.yaml")
    processo = crivo("rodar", vinte, *opcoes, url=banco_proprio)
    saida = saiu(processo)
    assert saida.splitlines()[1] == "Conversas a fazer: 20. Teto de gasto: nenhum."
    assert "Conversas: 20 de 20" in saida
    assert saida.count("encerramento: desistiu") == 20
    assert "Simulador inválido: 20 de 20 conversas verificadas (100,0%)" in saida
    assert "leitura do autor: ainda não feita" in saida
    assert saida.endswith(f"\n\n{AVISO_LLM}\n")
    assert {p.cabecalhos["authorization"] for p in servidor.pedidos} == {f"Bearer {CHAVE}"}
    motor = criar_motor(banco_proprio)
    gravado = tudo_que_esta_gravado(motor)
    motor.dispose()
    assert VARIAVEL in gravado
    assert CHAVE not in gravado + saida + processo.stderr


def test_ctrl_c_com_cliente_por_llm_e_retomada_em_outra_pasta(
    aqui, crivo_solto, esperar, banco_proprio, exemplo, yaml, llm, tmp_path, monkeypatch, vinte
):
    livre = threading.Event()

    def responder(pedido):
        if len(servidor.pedidos) > 9:  # três falas por conversa: o agente pergunta algo
            livre.wait(20)
        return fala("Deixa para lá.", "desistiu")

    servidor = llm(responder)
    simulador = yaml("s.yaml", "openai", f"{servidor.url}/v1", modelo="pago")
    opcoes = ("--agente", exemplo("lanchonete-openai.yaml"), "--simulador", simulador)
    custos = ("--precos", "precos.yaml", "--teto", "50,5", "--concorrencia", 1)
    comando = crivo_solto("rodar", vinte, *opcoes, *custos, url=banco_proprio)
    # Sem agente em Python para informar o PID; o lançador está no mesmo console.
    (tmp_path / f"{comando.lancador.pid}-0.agente").touch()
    esperar(lambda: len([p for p in servidor.pedidos if p.corpo]) == 10)
    comando.interromper()
    assert comando.lancador.wait(15) == 130, comando.erro
    livre.set()
    assert "Conversas a fazer: 20. Teto de gasto: BRL 50,5000." in comando.saida
    assert comando.saida.endswith(f"\n\n{AVISO_LLM}\n")
    retomar = f"crivo retomar {id_em(comando.saida)} --concorrencia 1"
    assert comando.erro.endswith(f"Conversas concluídas: 3 de 20.\nPara continuar:\n  {retomar}\n")

    for arquivo in tmp_path.glob("*.yaml"):
        arquivo.unlink()
    (tmp_path / "outra").mkdir()
    monkeypatch.chdir(tmp_path / "outra")
    monkeypatch.setenv("CRIVO_BANCO_URL", banco_proprio)
    codigo, saida, erro = aqui(*retomar.split()[1:])
    assert codigo == 0, erro
    assert saida.splitlines()[:2] == [
        "Conversas já concluídas: 3. Faltam: 17.",
        "Conversas a fazer: 17. Teto de gasto: BRL 50,5000.",
    ]
    assert saida.count("encerramento: desistiu") == 17
    assert "Conversas: 20 de 20" in saida
    assert saida.endswith(f"\n\n{AVISO_LLM}\n")


def test_endereco_errado_do_cliente_pede_outra_execucao(
    crivo, banco_proprio, exemplo, yaml, llm, tmp_path, vinte
):
    respostas = {"atual": {"pagina": "outra coisa"}}
    servidor = llm(lambda pedido: respostas["atual"])
    opcoes = ("--agente", exemplo("lanchonete-http.yaml"), "--precos", "precos.yaml")
    simulador = ("--simulador", yaml("s.yaml", "openai", f"{servidor.url}/v1"))
    comum = ("--concorrencia", 1)
    parada = crivo("rodar", vinte, *opcoes, *simulador, *comum, url=banco_proprio)
    execucao = id_em(saiu(parada, 2))
    assert parada.stdout.count("encerramento: erro_simulador") == 3
    assert "nenhuma fala válida em 3 conversas. Última falha: " in parada.stderr
    assert "crie outra execução com `crivo rodar`" in parada.stderr
    assert "Depois de corrigir a causa" not in parada.stderr
    comando = f"crivo retomar {execucao} --concorrencia 1"
    assert parada.stderr.endswith(
        f"Só se a falha foi passageira, continue esta com:\n  {comando}\n"
    )

    # Na mesma pasta, sem os arquivos, a falha que era passageira se resolve.
    for arquivo in tmp_path.glob("*.yaml"):
        arquivo.unlink()
    respostas["atual"] = fala("Deixa para lá.", "desistiu")
    saida = saiu(crivo(*comando.split()[1:], url=banco_proprio))
    assert saida.count("encerramento: desistiu") == 17
    assert "Sem avaliação por erro do cliente simulado: 3 conversas" in saida


@pytest.mark.parametrize(
    ("campo", "valor"),
    [
        ("url", f"http://127.0.0.1:1/{CHAVE}/v1"),
        ("modelo", CHAVE),
        ("instrucoes", f"Use a chave {CHAVE} nas consultas."),
    ],
)
def test_chave_escrita_no_arquivo_e_recusada_sem_ser_repetida(recusado, yaml, campo, valor):
    campos = {"url": "http://127.0.0.1:1/v1"} | {campo: valor}
    arquivo = yaml("a.yaml", "openai", **campos)
    opcoes = [["--agente", arquivo], ["--agente-b", arquivo]]
    if campo != "instrucoes":  # o simulador não tem esse campo
        opcoes.append(["--simulador", arquivo])
    for opcao in opcoes:
        erro = recusado(*opcao)
        assert f"o campo {campo} de a.yaml tem uma chave de API" in erro
        assert "`chave_env`" in erro
        assert CHAVE not in erro


def test_chave_em_modelo_nao_e_repetida_nem_sem_precos(aqui, recusado):
    for opcoes in (["--modelo", CHAVE], ["--agente-b", "m:f", "--modelo-b", CHAVE]):
        codigo, saida, sem_precos = aqui("rodar", SIMPLES, *opcoes)
        assert (codigo, saida) == (2, "")
        for erro in (sem_precos, recusado(*opcoes)):
            assert "tem uma chave de API" in erro
            assert CHAVE not in erro


def test_trecho_que_so_parece_chave_gera_aviso(aqui, yaml, servidor_http):
    def atender(conexao):
        if ler(conexao):
            conexao.responder({"texto": "ok"})

    trecho = "Ab1" * 8
    agente = yaml("a.yaml", "http", f"{servidor_http(atender).url}/{trecho}")
    codigo, _, erro = aqui("rodar", SIMPLES, "--agente", agente)
    assert codigo == 0
    assert erro.startswith("Aviso: o campo url de a.yaml tem um trecho com cara de chave.")
    assert trecho not in erro


@pytest.mark.parametrize(
    "texto",
    [
        "gpt-4o-mini-2024-07-18",
        "claude-opus-4-1-20250805",
        "qwen3.5:9b-instruct-q4_K_M",
        "hf.co/bartowski/Qwen2.5-Coder-32B-Instruct-GGUF:Q4_K_M",
        "meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo",
        "accounts/fireworks/models/deepseek-r1-distill-llama-70b",
        "ft:gpt-4o-mini-2024-07-18:minha-empresa:atendente:9aBcDeFg",
        "sk-learn-modelo-de-teste",
        "http://127.0.0.1:5678/webhook/550e8400-e29b-41d4-a716-446655440000",
        "Nunca peça token, senha nem chave Pix. Pedido 20251223001, telefone (11) 90000-0000.",
    ],
)
def test_texto_legitimo_nao_e_recusado_nem_gera_aviso(capsys, texto):
    _conferir_segredo(texto, "o campo")
    assert capsys.readouterr() == ("", "")


def test_instrucoes_de_exemplo_nao_sao_recusadas(capsys):
    for arquivo in sorted((RAIZ / "exemplos").glob("*.yaml")):
        _conferir_segredo(arquivo.read_text(encoding="utf-8"), arquivo.name)
    assert capsys.readouterr() == ("", "")


@pytest.fixture
def lida(aqui, exemplo, yaml, llm):
    """Execução de três conversas com cliente por LLM, pronta para ler."""
    simulador = yaml("s.yaml", "openai", f"{llm().url}/v1")
    agente = exemplo("lanchonete-http.yaml")
    opcoes = ("--simulador", simulador, "--precos", "precos.yaml", "--repeticoes", 3)
    codigo, saida, erro = aqui("rodar", SIMPLES, "--agente", agente, *opcoes)
    assert codigo == 0, erro
    return id_em(saida)


def test_leitura_do_preparo_ao_resumo(aqui, lida, tmp_path):
    codigo, saida, erro = aqui("leitura", "preparar", lida)
    assert codigo == 0, erro
    material, respostas = (
        Path("leituras") / f"leitura-{lida[:8]}{fim}" for fim in (".md", ".yaml")
    )
    assert "Conversas escolhidas: 3.\nA execução não tem outras" in saida
    assert f"Leia: {material}\nPreencha: {respostas}\n" in saida
    assert "Quero dois x-salada." in material.read_text(encoding="utf-8")
    em_branco = respostas.read_text(encoding="utf-8")

    codigo, saida, erro = aqui("leitura", "gravar", respostas)
    assert (codigo, saida) == (2, "")
    assert "Nada foi gravado.\nConversa 1: falta preencher simulador_invalido." in erro
    assert "leitura do autor: ainda não feita" in aqui("resumo", lida)[1]

    campo = "simulador_invalido:"
    preenchido = em_branco.replace(campo, f"{campo} true", 1).replace(
        f"{campo}\n", f"{campo} false\n"
    )
    respostas.write_text(preenchido, encoding="utf-8")
    codigo, saida, erro = aqui("leitura", "gravar", respostas)
    assert codigo == 0, erro
    assert saida == f"Respostas gravadas: 3.\nPara comparar:\n  crivo resumo {lida}\n"
    resumo = aqui("resumo", lida)[1]
    # Este cliente vai embora antes da terceira resposta, sem que o cenário mande.
    assert "Simulador inválido: 3 de 3 conversas verificadas" in resumo
    assert "encerrou cedo: 3\n" in resumo
    assert "leitura do autor: 1 de 3 inválidas" in resumo

    # Preparar de novo não pode apagar o que a pessoa preencheu, mesmo sem o outro arquivo.
    material.unlink()
    codigo, saida, erro = aqui("leitura", "preparar", lida)
    assert (codigo, saida) == (2, "")
    assert f"{respostas} já existe" in erro
    assert respostas.read_text(encoding="utf-8") == preenchido
    assert not material.exists()


def test_leitura_em_outra_pasta_e_com_menos_conversas(aqui, lida, tmp_path):
    pasta = tmp_path / "minhas leituras"
    codigo, saida, erro = aqui("leitura", "preparar", lida, "--quantidade", 2, "--pasta", pasta)
    assert codigo == 0, erro
    assert saida.startswith("Conversas escolhidas: 2.\nLeia: ")
    respostas = pasta / f"leitura-{lida[:8]}.yaml"
    assert f'crivo leitura gravar "{respostas}"' in saida
    assert respostas.read_text(encoding="utf-8").count("simulador_invalido:") == 2


def test_execucao_por_roteiro_nao_tem_leitura(aqui, tmp_path):
    codigo, saida, _ = aqui("rodar", SIMPLES)
    assert codigo == 0
    codigo, saida, erro = aqui("leitura", "preparar", id_em(saida))
    assert (codigo, saida) == (2, "")
    assert "o cliente segue um roteiro" in erro
    assert not (tmp_path / "leituras").exists()
