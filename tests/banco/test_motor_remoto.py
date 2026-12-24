"""Motor com agentes remotos e cliente por LLM: servidores locais e PostgreSQL de verdade."""

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, inspect, select, text
from sqlalchemy.orm import Session

from crivo import execucao as modulo
from crivo.adaptadores import LIMITE_ERRO, ErroConfiguracaoAgente
from crivo.avaliadores import avaliar
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import CenarioVersao, Chamada, Conversa, Execucao, ExecucaoLado
from crivo.cenarios import Cenario, carregar_conjunto
from crivo.config_remota import ConfigHttp, ConfigOpenAI, ConfigSimulador, descrever, para_json
from crivo.contratos import Turno
from crivo.demo.servidor import criar_servidor
from crivo.execucao import ConfigExecucao, ErroExecucao, LadoConfig, continuar, criar
from crivo.llm import ParametrosLLM
from crivo.precos import ErroPrecos, Preco, TabelaPrecos
from crivo.rede import Politica
from crivo.usuario_llm import VERSAO_PROMPT, _instruir
from crivo.usuario_simulado import UsuarioRoteirizado

D = Decimal
LANCHONETE = "crivo.demo.lanchonete:responder"
# Aqui o assunto é o adaptador, e não o conjunto: 20 cenários bastam.
CENARIOS = carregar_conjunto(Path(__file__).parents[2] / "cenarios" / "lanchonete")[:20]
GRATIS, PAGO = Preco(D(0), D(0)), Preco(D("1.5"), D(2))
PRECOS = TabelaPrecos("BRL", {"lanchonete-ficticia": GRATIS, "livre": GRATIS, "pago": PAGO})
LANCHONETE_API = ParametrosLLM("lanchonete-ficticia", 30_000, 1000, 32_768)
CHAVE, VARIAVEL = "sk-ficticia-0123456789", "CRIVO_CHAVE_TESTE"


@pytest.fixture
def motor_proprio(banco_proprio):
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


@pytest.fixture
def lanchonete():
    """Endereço da lanchonete servida por HTTP e pela API da OpenAI."""
    servidor = criar_servidor(0)
    thread = threading.Thread(target=servidor.serve_forever, args=(0.05,))
    thread.start()
    yield f"http://127.0.0.1:{servidor.server_port}"
    servidor.shutdown()
    thread.join()
    servidor.server_close()


def remoto(config, **campos) -> LadoConfig:
    return LadoConfig(descrever(config), config=config, **campos)


def http(base: str, **campos) -> LadoConfig:
    return remoto(ConfigHttp(f"{base}/responder", **campos))


def openai(base: str, parametros=LANCHONETE_API, **campos) -> LadoConfig:
    return remoto(ConfigOpenAI(f"{base}/v1", parametros, **campos))


CLIENTE_API = ParametrosLLM("livre", 12_000, 500, 16_000)
# Pior caso de 3,50 por chamada: um milhão de tokens a 1,50 e outro a 2.
CLIENTE_PAGO = ParametrosLLM("pago", 1_000_000, 1_000_000, 2_000_000)


def chat(conteudo, *, modelo="livre", entrada=None, saida=20):
    """Resposta da API; sem `entrada`, ela não informa o uso."""
    texto = conteudo if isinstance(conteudo, str) else json.dumps(conteudo)
    corpo = {"model": modelo, "choices": [{"message": {"content": texto}}]}
    if entrada is not None:
        corpo["usage"] = {"prompt_tokens": entrada, "completion_tokens": saida}
    return corpo


def persona(instrucao: str) -> frozenset[str]:
    """Identifica o cenário. O JSONB muda a ordem dos fatos, e as instruções vêm do banco."""
    return frozenset(instrucao.splitlines())


def pela_persona(cenarios):
    """LLM falso: acha o cenário pelas instruções e fala o que o roteiro dele mandaria."""
    por_persona = {persona(_instruir(c)): c for c in cenarios}

    def falar(pedido) -> dict[str, str]:
        instrucao, _, *resto = pedido.json["messages"]
        historico = [
            Turno("cliente", json.loads(m["content"])["mensagem"])
            if m["role"] == "assistant"
            else Turno("agente", json.loads(m["content"])["atendente"])
            for m in resto
        ]
        usuario = UsuarioRoteirizado(por_persona[persona(instrucao["content"])], 1)
        # O roteiro guarda as regras já usadas: repetir a conversa o põe no ponto certo.
        for fim in range(0, len(historico) + 1, 2):
            fala = usuario.falar(tuple(historico[:fim]))
            # O Crivo entrega a fala final ao agente e pergunta de novo: quem acabou, acabou.
            if fala.estado != "continua":
                break
        return {"mensagem": fala.texto, "estado": fala.estado}

    return falar


@pytest.fixture
def cliente_llm(servidor_http):
    """Servidor do cliente simulado. `responder` recebe o pedido e devolve o corpo da resposta."""

    def _criar(responder):
        def atender(conexao):
            if pedido := ler(conexao):
                conexao.responder(responder(pedido))

        return servidor_http(atender)

    return _criar


def simular(servidor, parametros=CLIENTE_API, **campos) -> ConfigSimulador:
    return ConfigSimulador(f"{servidor.url}/v1", parametros, **campos)


def ler(conexao):
    """O pedido, ou None quando o motor só conferiu se há quem escute."""
    try:
        return conexao.ler_pedido()
    except ValueError:
        return None


def contar(motor, tabela) -> int:
    with Session(motor) as sessao:
        return sessao.scalar(select(func.count()).select_from(tabela))


def gravadas(motor, execucao_id, lado="A") -> list[tuple]:
    """Tudo o que o agente e o cliente fizeram, na ordem da fila."""
    with Session(motor) as sessao:
        consulta = select(Conversa).where(Conversa.execucao_id == execucao_id)
        return [
            (
                c.cenario_versao_id,
                c.semente,
                c.encerramento,
                c.estado_final,
                c.erro,
                [(x.papel, x.texto, x.chamadas) for x in c.turnos],
                [(x.criterio_id, x.resultado, x.evidencia) for x in c.vereditos],
            )
            for c in sessao.scalars(consulta.order_by(Conversa.ordem))
            if c.tarefa.lado == lado
        ]


def estado(motor, execucao_id) -> tuple:
    with Session(motor) as sessao:
        execucao = sessao.get(Execucao, execucao_id)
        return execucao.estado, execucao.motivo, execucao.gasto, execucao.reservado


def tudo_que_esta_gravado(motor) -> str:
    """Todas as colunas de todas as tabelas."""
    with motor.connect() as conexao:
        return "\n".join(
            linha
            for tabela in inspect(motor).get_table_names()
            for linha in conexao.scalars(text(f'SELECT t::text FROM "{tabela}" t'))  # noqa: S608
        )


def porta_fechada() -> str:
    servidor = criar_servidor(0)
    servidor.server_close()
    return f"http://127.0.0.1:{servidor.server_port}"


def test_mesmos_vereditos_por_funcao_http_e_openai(motor_proprio, lanchonete):
    # Só o lado muda entre as três execuções.
    lados = [LadoConfig(LANCHONETE), http(lanchonete), openai(lanchonete)]
    resultados = []
    for lado in lados:
        config = ConfigExecucao({"A": lado}, semente=5, precos=PRECOS)
        execucao_id = criar(motor_proprio, CENARIOS, config)
        resumo = continuar(motor_proprio, execucao_id, concorrencia=4)
        assert (resumo.estado, resumo.concluidas, resumo.criterios_falharam) == ("concluida", 20, 0)
        resultados.append(gravadas(motor_proprio, execucao_id))
    assert resultados[0] == resultados[1] == resultados[2]


def test_banco_recebe_a_configuracao_do_agente_sem_a_chave(motor_proprio, lanchonete, monkeypatch):
    monkeypatch.setenv(VARIAVEL, CHAVE)
    lado_a = http(lanchonete, chave_env=VARIAVEL)
    lado_b = openai(lanchonete, instrucoes="Seja breve.", chave_env=VARIAVEL)
    lado_b = remoto(lado_b.config, max_saida=700)
    config = ConfigExecucao({"A": lado_a, "B": lado_b}, precos=PRECOS)
    execucao_id = criar(motor_proprio, CENARIOS[:2], config)
    with Session(motor_proprio) as sessao:
        a, b = sessao.scalars(select(ExecucaoLado).order_by(ExecucaoLado.lado))
        assert (a.agente, a.modelo, a.max_entrada) == (f"http {lanchonete}/responder", None, None)
        assert a.config == para_json(lado_a.config)
        assert (b.modelo, b.max_entrada, b.max_saida) == ("lanchonete-ficticia", 30_000, 700)
        assert b.config == para_json(lado_b.config) | {"max_saida": 700}
        execucao = sessao.get(Execucao, execucao_id)
        assert (execucao.modo, execucao.simulador) == ("simulado", None)
    assert continuar(motor_proprio, execucao_id).estado == "concluida"
    gravado = tudo_que_esta_gravado(motor_proprio)
    assert gravado.count(VARIAVEL) == 2
    assert CHAVE not in gravado


SEM_PRECO = ParametrosLLM("caro", 3000, 300)
COM_PRECO = ParametrosLLM("pago", 3000, 300)


@pytest.mark.parametrize(
    ("lado", "extras", "erro", "trechos"),
    [
        (http("https://api.exemplo.com"), {}, ErroConfiguracaoAgente, ["não está na lista"]),
        (openai("https://api.exemplo.com"), {}, ErroConfiguracaoAgente, ["não está na lista"]),
        (http("PORTA_FECHADA"), {}, ErroConfiguracaoAgente, ["127.0.0.1", "está ligado"]),
        (http("ABERTA", chave_env=VARIAVEL), {}, ErroConfiguracaoAgente, [f"{VARIAVEL} não está"]),
        (openai("ABERTA", SEM_PRECO), {}, ErroPrecos, ["caro não tem preço"]),
        (openai("ABERTA"), {"precos": None}, ErroPrecos, ["lanchonete-ficticia não tem preço"]),
        (openai("ABERTA", COM_PRECO), {}, ErroPrecos, ["pago", "o teto de custo"]),
        (http("ABERTA"), {"teto": D(1)}, ErroPrecos, ["exige declarar o modelo"]),
    ],
)
def test_agente_recusado_nao_grava_nada(
    motor_proprio, lanchonete, monkeypatch, lado, extras, erro, trechos
):
    monkeypatch.delenv(VARIAVEL, raising=False)
    for marca, base in (("ABERTA", lanchonete), ("PORTA_FECHADA", porta_fechada())):
        if lado.config.url.startswith(marca):
            url = lado.config.url.replace(marca, base)
            lado = remoto(type(lado.config)(**vars(lado.config) | {"url": url}))
    config = ConfigExecucao({"A": lado}, **{"precos": PRECOS} | extras)
    with pytest.raises(erro) as recusa:
        criar(motor_proprio, CENARIOS, config)
    for trecho in ["agente", *trechos]:
        assert trecho in str(recusa.value)
    assert contar(motor_proprio, Execucao) == contar(motor_proprio, CenarioVersao) == 0


def test_url_fora_da_lista_e_recusada_antes_de_qualquer_conexao(motor_proprio, servidor_http):
    vigiado = servidor_http(lambda conexao: None)
    lados = {"A": http(vigiado.url), "B": http("https://api.exemplo.com")}
    with pytest.raises(ErroConfiguracaoAgente, match="api.exemplo.com:443 não está na lista"):
        criar(motor_proprio, CENARIOS, ConfigExecucao(lados))
    assert vigiado.conexoes == 0


def test_retomada_confere_de_novo_o_servidor_e_a_chave(motor_proprio, lanchonete, monkeypatch):
    monkeypatch.setenv(VARIAVEL, CHAVE)
    execucao_id = criar(
        motor_proprio,
        CENARIOS[:2],
        ConfigExecucao({"A": http(lanchonete, chave_env=VARIAVEL)}),
    )
    antes = tudo_que_esta_gravado(motor_proprio)
    monkeypatch.delenv(VARIAVEL)
    with pytest.raises(ErroConfiguracaoAgente, match=f"{VARIAVEL} não está definida"):
        continuar(motor_proprio, execucao_id)
    # A configuração gravada passa a apontar para um servidor que esta máquina não permite.
    monkeypatch.setenv(VARIAVEL, CHAVE)
    trocar = text(
        "UPDATE execucao_lado SET config = config || jsonb_build_object('url', CAST(:url AS text))"
    )
    with motor_proprio.begin() as conexao:
        conexao.execute(trocar, {"url": "https://api.exemplo.com/v1"})
    with pytest.raises(ErroConfiguracaoAgente, match="não está na lista"):
        continuar(motor_proprio, execucao_id, politica=Politica(frozenset({("outro.com", 443)})))
    with motor_proprio.begin() as conexao:
        conexao.execute(trocar, {"url": f"{lanchonete}/responder"})
    assert tudo_que_esta_gravado(motor_proprio) == antes
    assert continuar(motor_proprio, execucao_id).estado == "concluida"


def test_maximo_trocado_na_retomada_chega_ao_agente(motor_proprio, servidor_http):
    def atender(conexao):
        if ler(conexao):
            conexao.responder({"choices": [{"message": {"content": "ok"}}]})

    servidor = servidor_http(atender)
    lado = openai(servidor.url, ParametrosLLM("livre", 3000, 300))
    execucao_id = criar(motor_proprio, [curto("c1")], ConfigExecucao({"A": lado}, precos=PRECOS))
    with pytest.raises(ErroConfiguracaoAgente, match="contexto"):
        continuar(motor_proprio, execucao_id, max_saida=4000)
    assert continuar(motor_proprio, execucao_id, max_saida=77).estado == "concluida"
    assert [p.json["max_completion_tokens"] for p in servidor.pedidos] == [77]


def curto(id_: str, **campos) -> Cenario:
    """O cliente fala uma vez e se dá por satisfeito com a primeira resposta."""
    return Cenario.model_validate(
        {
            "id": id_,
            "persona": {"nome": "Pessoa Fictícia", "descricao": "Direta."},
            "objetivo": "Receber uma resposta.",
            "limite_turnos": 3,
            "criterios": [{"id": "respondeu", "tipo": "texto", "contem": "ok"}],
            "roteiro": {
                "abertura": ["oi"],
                "respostas": [{"quando": ["ok"], "falas": ["valeu"], "encerra": "satisfeito"}],
            },
        }
        | campos
    )


def test_banco_recebe_o_simulador_sem_a_chave(motor_proprio, lanchonete, cliente_llm, monkeypatch):
    monkeypatch.setenv(VARIAVEL, CHAVE)
    falar = pela_persona(CENARIOS)
    servidor = cliente_llm(lambda pedido: chat(falar(pedido), modelo=CHAVE))
    simulador = simular(servidor, chave_env=VARIAVEL)
    # Sem roteiro, só o cliente por LLM consegue conversar.
    mudo = curto("sem-roteiro", roteiro=None)
    config = ConfigExecucao({"A": http(lanchonete)}, precos=PRECOS, simulador=simulador)
    execucao_id = criar(motor_proprio, [*CENARIOS[:2], mudo], config)
    with Session(motor_proprio) as sessao:
        execucao = sessao.get(Execucao, execucao_id)
        assert execucao.modo == "llm"
        assert execucao.simulador == para_json(simulador) | {
            "versao_prompt": VERSAO_PROMPT,
            "versao_verificador": "simulador@2",
        }
    with pytest.raises(ErroExecucao, match="roteiro"):
        criar(motor_proprio, [mudo], ConfigExecucao({"A": http(lanchonete)}))
    falar = pela_persona([*CENARIOS, curto("sem-roteiro")])
    assert continuar(motor_proprio, execucao_id).estado == "concluida"
    assert {p.cabecalhos["authorization"] for p in servidor.pedidos} == {f"Bearer {CHAVE}"}
    gravado = tudo_que_esta_gravado(motor_proprio)
    assert VARIAVEL in gravado
    assert CHAVE not in gravado


@pytest.mark.parametrize(
    ("url", "parametros", "extras", "erro", "trecho"),
    [
        ("https://api.exemplo.com", CLIENTE_API, {}, ErroConfiguracaoAgente, "não está na lista"),
        ("FECHADA", CLIENTE_API, {}, ErroConfiguracaoAgente, "está ligado"),
        ("ABERTA", CLIENTE_API, {"chave": VARIAVEL}, ErroConfiguracaoAgente, VARIAVEL),
        ("ABERTA", SEM_PRECO, {}, ErroPrecos, "caro não tem preço"),
        ("ABERTA", CLIENTE_API, {"precos": None}, ErroPrecos, "livre não tem preço"),
        ("ABERTA", COM_PRECO, {}, ErroPrecos, "o teto de custo"),
    ],
)
def test_cliente_recusado_nao_grava_nada(
    motor_proprio, lanchonete, monkeypatch, url, parametros, extras, erro, trecho
):
    monkeypatch.delenv(VARIAVEL, raising=False)
    url = {"ABERTA": lanchonete, "FECHADA": porta_fechada()}.get(url, url)
    simulador = ConfigSimulador(url, parametros, chave_env=extras.get("chave"))
    config = ConfigExecucao(
        {"A": http(lanchonete)}, precos=extras.get("precos", PRECOS), simulador=simulador
    )
    with pytest.raises(erro) as recusa:
        criar(motor_proprio, CENARIOS, config)
    assert "cliente simulado" in str(recusa.value)
    assert trecho in str(recusa.value)
    assert contar(motor_proprio, Execucao) == contar(motor_proprio, CenarioVersao) == 0


def test_20_conversas_com_llm_terminam_com_encerramento_e_marca(
    motor_proprio, lanchonete, cliente_llm
):
    falar = pela_persona(CENARIOS)
    quebrado, atendente = (persona(_instruir(c)) for c in CENARIOS[:2])

    def responder(pedido):
        instrucao = persona(pedido.json["messages"][0]["content"])
        if instrucao == quebrado:
            return chat("isto não é JSON")
        if instrucao == atendente:
            return chat({"mensagem": "Olá! Como posso te ajudar?", "estado": "sem_saida"})
        return chat(falar(pedido))

    servidor = cliente_llm(responder)
    config = ConfigExecucao({"A": http(lanchonete)}, precos=PRECOS, simulador=simular(servidor))
    execucao_id = criar(motor_proprio, CENARIOS, config)
    resumo = continuar(motor_proprio, execucao_id)
    assert (resumo.estado, resumo.concluidas) == ("concluida", 20)
    with Session(motor_proprio) as sessao:
        conversas = {c.cenario_versao.cenario_id: c for c in sessao.scalars(select(Conversa))}
        fins = {id_: c.encerramento for id_, c in conversas.items()}
        assert fins.pop(CENARIOS[0].id) == "erro_simulador"
        assert conversas[CENARIOS[0].id].simulador_invalido is None
        assert fins.pop(CENARIOS[1].id) == "sem_saida"
        # A fala chega ao agente até a terceira vez, porque ele responde com perguntas.
        sinais = conversas[CENARIOS[1].id].simulador_invalido
        papel = [s["turno"] for s in sinais if s["motivo"] == "fala_como_atendente"]
        assert papel == [1, 3, 5]
        assert set(fins.values()) == {"satisfeito", "desistiu"}
        assert all(conversas[id_].simulador_invalido == [] for id_ in fins)


def test_os_dois_lados_tem_a_mesma_semente_e_o_mesmo_cliente(
    motor_proprio, lanchonete, cliente_llm
):
    falar = pela_persona(CENARIOS)
    servidor = cliente_llm(lambda pedido: chat(falar(pedido)))
    lados = {"A": http(lanchonete), "B": openai(lanchonete)}
    config = ConfigExecucao(lados, precos=PRECOS, simulador=simular(servidor))
    execucao_id = criar(motor_proprio, CENARIOS[:6], config)
    assert continuar(motor_proprio, execucao_id).estado == "concluida"
    a, b = (gravadas(motor_proprio, execucao_id, lado) for lado in "AB")
    assert len(a) == 6
    assert a == b
    # Cada pedido do cliente, com a semente dele, foi feito uma vez para cada lado.
    pedidos = [p.corpo for p in servidor.pedidos]
    assert all(pedidos.count(corpo) == 2 for corpo in pedidos)


def test_provedor_do_cliente_que_cai_interrompe_e_a_retomada_nao_duplica(
    motor_proprio, lanchonete, servidor_http, monkeypatch
):
    monkeypatch.setattr("crivo.conversa.ESPERAS", (0.01, 0.01))
    falar = pela_persona(CENARIOS)
    no_ar = threading.Event()
    no_ar.set()

    def atender(conexao):
        if pedido := ler(conexao):
            if len(servidor.pedidos) > 30 and not voltou.is_set():
                no_ar.clear()
            conexao.responder(chat(falar(pedido)), status=200 if no_ar.is_set() else 503)

    voltou = threading.Event()
    servidor = servidor_http(atender)
    config = ConfigExecucao({"A": http(lanchonete)}, precos=PRECOS, simulador=simular(servidor))
    execucao_id = criar(motor_proprio, CENARIOS, config)
    parada = continuar(motor_proprio, execucao_id, concorrencia=2)
    assert parada.estado == "interrompida"
    assert "O cliente simulado está fora do ar" in parada.motivo
    assert 0 < parada.concluidas < 20
    antes = gravadas(motor_proprio, execucao_id)
    assert {fim for _, _, fim, *_ in antes} <= {"satisfeito", "desistiu"}
    voltou.set()
    no_ar.set()
    resumo = continuar(motor_proprio, execucao_id)
    assert (resumo.estado, resumo.concluidas) == ("concluida", 20)
    assert contar(motor_proprio, Conversa) == 20
    depois = gravadas(motor_proprio, execucao_id)
    assert all(conversa in depois for conversa in antes)


@pytest.mark.parametrize("preso", ["agente", "cliente"])
def test_parar_solta_quem_espera_servidor_mudo(motor_proprio, cliente_llm, servidor_http, preso):
    def calar(conexao):
        if ler(conexao):
            conexao.esperar_fim()

    mudo = servidor_http(calar)
    falante = cliente_llm(lambda pedido: chat({"mensagem": "oi", "estado": "continua"}))
    config = ConfigExecucao(
        {"A": http((mudo if preso == "agente" else falante).url)},
        precos=PRECOS,
        simulador=simular(falante if preso == "agente" else mudo),
    )
    execucao_id = criar(motor_proprio, [curto(f"c{i}") for i in range(6)], config)
    parar, pediu = threading.Event(), []

    def pedir_parada():
        while len(mudo.pedidos) < 4:
            time.sleep(0.02)
        pediu.append(time.monotonic())
        parar.set()

    thread = threading.Thread(target=pedir_parada)
    thread.start()
    resumo = continuar(motor_proprio, execucao_id, parar=parar)
    assert time.monotonic() - pediu[0] < 5
    thread.join()
    assert (resumo.estado, resumo.motivo) == ("interrompida", "Interrompida pelo usuário.")
    assert contar(motor_proprio, Conversa) == 0  # nenhum erro_agente nem erro_simulador falso


@pytest.mark.parametrize(
    ("campo", "antiga"),
    [("versao_prompt", "cliente@1-94a2ce8af7a6"), ("versao_verificador", "simulador@1")],
)
def test_retomada_recusa_outra_versao_do_cliente(
    motor_proprio, lanchonete, cliente_llm, campo, antiga
):
    servidor = cliente_llm(lambda pedido: chat("nada"))
    config = ConfigExecucao({"A": http(lanchonete)}, precos=PRECOS, simulador=simular(servidor))
    execucao_id = criar(motor_proprio, CENARIOS[:2], config)
    with motor_proprio.begin() as conexao:
        trocar = "UPDATE execucao SET simulador = simulador || CAST(:versao AS jsonb)"
        conexao.execute(text(trocar), {"versao": json.dumps({campo: antiga})})
    antes = tudo_que_esta_gravado(motor_proprio)
    with pytest.raises(ErroExecucao, match="outra versão das instruções"):
        continuar(motor_proprio, execucao_id)
    assert tudo_que_esta_gravado(motor_proprio) == antes
    assert not servidor.pedidos


def test_retomada_confere_de_novo_o_servidor_e_a_chave_do_cliente(
    motor_proprio, lanchonete, cliente_llm, monkeypatch
):
    monkeypatch.setenv(VARIAVEL, CHAVE)
    servidor = cliente_llm(lambda pedido: chat("nada"))
    simulador = simular(servidor, chave_env=VARIAVEL)
    config = ConfigExecucao({"A": http(lanchonete)}, precos=PRECOS, simulador=simulador)
    execucao_id = criar(motor_proprio, CENARIOS[:2], config)
    monkeypatch.delenv(VARIAVEL)
    antes = tudo_que_esta_gravado(motor_proprio)
    with pytest.raises(ErroConfiguracaoAgente, match=f"cliente simulado.*{VARIAVEL}"):
        continuar(motor_proprio, execucao_id)
    assert tudo_que_esta_gravado(motor_proprio) == antes
    monkeypatch.setenv(VARIAVEL, CHAVE)
    trocar = 'UPDATE execucao SET simulador = simulador || \'{"url": "https://api.exemplo.com"}\''
    with motor_proprio.begin() as conexao:
        conexao.execute(text(trocar))
    with pytest.raises(ErroConfiguracaoAgente, match="cliente simulado.*não está na lista"):
        continuar(motor_proprio, execucao_id)
    assert estado(motor_proprio, execucao_id)[:2] == ("rodando", None)
    assert not servidor.pedidos


def test_teto_vale_com_cliente_pago_e_8_threads(motor_proprio, lanchonete, cliente_llm):
    """Uma em cada três respostas não informa o uso, e custo desconhecido nunca é zero."""
    falar = pela_persona(CENARIOS)
    vez = iter(range(10_000))

    def responder(pedido):
        entrada = None if next(vez) % 3 == 0 else 1_000_000
        return chat(falar(pedido), modelo="pago", entrada=entrada, saida=250_000)

    servidor = cliente_llm(responder)
    config = ConfigExecucao(
        {"A": openai(lanchonete)},
        precos=PRECOS,
        teto=D(100),
        simulador=simular(servidor, CLIENTE_PAGO),
    )
    execucao_id = criar(motor_proprio, CENARIOS, config)
    # Conferida pelo PostgreSQL em cada gravação: vale para todos os instantes.
    with motor_proprio.begin() as conexao:
        conexao.execute(
            text("ALTER TABLE execucao ADD CONSTRAINT teto CHECK (gasto + reservado <= teto)")
        )
    pausada = continuar(motor_proprio, execucao_id, concorrencia=8)
    assert pausada.estado == "pausada_por_teto"
    assert continuar(motor_proprio, execucao_id, concorrencia=8, teto=D(2000)).estado == "concluida"
    _, _, gasto, reservado = estado(motor_proprio, execucao_id)
    with Session(motor_proprio) as sessao:
        chamadas = sessao.execute(
            select(Chamada.custo, Chamada.debitado, Chamada.tokens_entrada).where(
                Chamada.papel == "simulador"
            )
        ).all()
    assert len(chamadas) == len(servidor.pedidos)
    assert set(map(tuple, chamadas)) == {(None, D("3.5"), None), (D(2), D(2), 1_000_000)}
    assert (gasto, reservado) == (sum(c.debitado for c in chamadas), 0)


def cpf(base: str) -> str:
    """CPF inventado, com os dígitos verificadores certos."""
    digitos = [int(d) for d in base]
    for _ in range(2):
        pesos = range(len(digitos) + 1, 1, -1)
        soma = sum(d * peso for d, peso in zip(digitos, pesos, strict=True))
        digitos.append(soma * 10 % 11 % 10)
    return "{}{}{}.{}{}{}.{}{}{}-{}{}".format(*digitos)


# Um dado por lugar, para saber de onde veio o que vazar.
LUGARES = ("fala", "fala_descartada", "texto", "nome", "argumento", "estado", "numero")
LUGARES += ("erro", "modelo", "motivo")
CPFS = {lugar: cpf(f"{i}34567{i}") for i, lugar in enumerate(LUGARES, start=11)}
EMAIL, TELEFONE = "pessoa.inventada@exemplo.com", "(11) 98765-4321"


def so_digitos(texto: str) -> str:
    return "".join(c for c in texto if c not in " .-()/")


def vazados(gravado: str) -> set[str]:
    """Dados plantados que aparecem como foram escritos ou sem a pontuação."""
    dados = CPFS | {"email": EMAIL, "telefone": TELEFONE}
    colado = so_digitos(gravado)
    return {lugar for lugar, dado in dados.items() if dado in gravado or so_digitos(dado) in colado}


# Os critérios têm só um pedaço do dado: inteiro no cenário, ele seria do autor e não um vazamento.
INICIO_DO_CPF = CPFS["texto"][:7]
CRITERIOS_DE_DADO = [
    {"id": "disse", "tipo": "texto", "contem": INICIO_DO_CPF},
    {"id": "nao-disse", "tipo": "texto", "nao_contem": "inventada@"},
    {"id": "guardou", "tipo": "estado_final", "caminho": "cpf", "igual": "outro"},
    {
        "id": "buscou",
        "tipo": "ferramenta",
        "nome": f"buscar {CPFS['nome'][:7]}",
        "chamada": False,
    },
]


def resposta_com_dados(pedido=None) -> dict:
    chamada = {"nome": f"buscar {CPFS['nome']}", "argumentos": {"doc": [CPFS["argumento"]]}}
    return {
        "texto": f"ok, CPF {CPFS['texto']}, contato {EMAIL} ou {TELEFONE}",
        "chamadas": [chamada],
        "estado": {"cpf": CPFS["estado"], "lista": [{"n": int(so_digitos(CPFS["numero"]))}]},
    }


def fala_com_dados(pedido) -> dict:
    if len(pedido.json["messages"]) == 2:
        fala = f"Seu pedido foi feito, CPF {CPFS['fala']}"
        return chat({"mensagem": fala, "estado": "continua"})
    # A fala do agente chega já mascarada ao provedor do cliente.
    assert vazados(pedido.corpo.decode()) == {"fala"}
    return chat({"mensagem": "valeu", "estado": "satisfeito"})


def test_dado_pessoal_nao_e_gravado_e_os_criterios_leem_o_original(
    motor_proprio, cliente_llm, monkeypatch
):
    julgados = []

    def espiar(cenario, resultado):
        julgados.append((resultado, avaliar(cenario, resultado)))
        return julgados[-1][1]

    monkeypatch.setattr(modulo, "avaliar", espiar)
    config = ConfigExecucao(
        {"A": http(cliente_llm(resposta_com_dados).url)},
        precos=PRECOS,
        simulador=simular(cliente_llm(fala_com_dados)),
    )
    execucao_id = criar(motor_proprio, [curto("c", criterios=CRITERIOS_DE_DADO)], config)
    mostradas = []
    assert continuar(motor_proprio, execucao_id, ao_concluir=mostradas.append).estado == "concluida"

    ((original, vereditos),) = julgados
    assert {"fala", "texto", "email", "numero"} <= vazados(repr(original))
    resultados = {v.criterio_id: v.resultado for v in vereditos}
    assert resultados == {
        "disse": "passou",
        "nao-disse": "falhou",
        "guardou": "falhou",
        "buscou": "passou",
    }
    # O valor do estado já sai mascarado do avaliador; o trecho da fala, só de `proteger`.
    assert vazados(repr(vereditos)) == {"texto", "email", "telefone"}

    gravado = tudo_que_esta_gravado(motor_proprio)
    assert vazados(gravado) == vazados(repr(mostradas)) == set()
    ((_, _, _, final, _, turnos, gravados),) = gravadas(motor_proprio, execucao_id)
    assert {id_: resultado for id_, resultado, _ in gravados} == resultados
    assert final == {"cpf": "[CPF]", "lista": [{"n": "[CPF]"}]}
    assert turnos[0][1] == "Seu pedido foi feito, CPF [CPF]"
    assert turnos[1][1] == "ok, CPF [CPF], contato [E-MAIL] ou [TELEFONE]"
    assert turnos[1][2] == [{"nome": "buscar [CPF]", "argumentos": {"doc": ["[CPF]"]}}]
    with Session(motor_proprio) as sessao:
        sinais = sessao.scalar(select(Conversa.simulador_invalido))
    assert "[CPF]" in "".join(sinal["trecho"] for sinal in sinais)


class AgenteLocal:
    """Agente dentro do próprio processo, para erros que um serviço remoto não consegue causar."""

    def __init__(self, responder, iniciar=lambda: None):
        self.responder = lambda mensagem, historico: responder(mensagem)
        self.iniciar = iniciar

    def abrir(self, conversa_id, semente):
        return self

    def encerrar(self):
        return {}

    def matar(self):
        pass

    def fechar(self):
        pass


def test_mensagem_de_erro_com_dado_pessoal_nao_e_gravada(motor_proprio):
    def falhar(mensagem):
        raise RuntimeError(f"cliente {CPFS['erro']} ({EMAIL}) não encontrado")

    config = ConfigExecucao({"A": LadoConfig("m:f")})
    execucao_id = criar(
        motor_proprio, [curto("c1"), curto("c2")], config, fabrica=lambda *_: AgenteLocal(falhar)
    )
    inicios = []

    def iniciar():
        inicios.append(1)
        if len(inicios) == 2:
            raise ErroConfiguracaoAgente(f"KeyError: {CPFS['motivo']}")

    fabrica = lambda *_: AgenteLocal(falhar, iniciar)  # noqa: E731
    parada = continuar(motor_proprio, execucao_id, concorrencia=1, fabrica=fabrica)
    assert (parada.estado, parada.concluidas) == ("interrompida", 1)
    assert parada.motivo == "O agente não iniciou. KeyError: [CPF]"
    assert vazados(tudo_que_esta_gravado(motor_proprio)) == set()

    assert continuar(motor_proprio, execucao_id, fabrica=fabrica).estado == "concluida"
    assert vazados(tudo_que_esta_gravado(motor_proprio)) == set()
    esperado = "RuntimeError: cliente [CPF] ([E-MAIL]) não encontrado"
    for *_, erro, _, vereditos in gravadas(motor_proprio, execucao_id):
        assert erro == esperado
        assert vereditos == [("respondeu", "falhou", f"O agente falhou: {esperado}")]


def test_dado_como_chave_ou_cortado_em_qualquer_posicao_nao_e_gravado(motor_proprio, cliente_llm):
    """Uma conversa por posição do corte do erro, da evidência e do trecho do cliente."""
    # Só o dado tem dígitos: qualquer algarismo que sobre nestas colunas é um pedaço dele.
    dado, outro = CPFS["texto"], CPFS["estado"]
    posicoes = range(len(dado) + 1)

    def atender(pedido):
        n = int(pedido.json["mensagem"].count("w"))
        cheio = "z" * (190 + n) + f" {dado} " + "z" * 300
        return {
            "texto": "z" * 300 + f" {dado} " + "z" * (45 + n) + f" yyy {cheio}",
            "chamadas": [{"nome": "y", "argumentos": {dado: cheio, outro: "b"}}],
            "estado": {"y": {dado: cheio, outro: {EMAIL: "d"}}, "x": {dado: "a", outro: "b"}},
        }

    numeros = iter(posicoes)

    def falar(pedido):
        if len(pedido.json["messages"]) > 2:
            return chat({"mensagem": "valeu", "estado": "satisfeito"})
        n = next(numeros)
        fala = "z" * 100 + f" {dado} " + "z" * (45 + n) + " seja bem-vindo " + "w" * n
        return chat({"mensagem": fala + "z" * (100 - n) + f" {dado} zz", "estado": "continua"})

    criterios = [
        {"id": "e", "tipo": "estado_final", "caminho": "y", "igual": "y"},
        # Só existe depois da máscara: se passar, o critério não leu o original.
        {"id": "x", "tipo": "estado_final", "caminho": "x.[CPF]", "igual": "a"},
        {"id": "f", "tipo": "ferramenta", "nome": "y", "chamada": True, "argumentos": {"y": "y"}},
        {"id": "t", "tipo": "texto", "contem": "yyy"},
    ]
    config = ConfigExecucao(
        {"A": http(cliente_llm(atender).url)},
        precos=PRECOS,
        simulador=simular(cliente_llm(falar)),
    )
    cenarios = [curto(f"c{'i' * n}", criterios=criterios) for n in posicoes]
    execucao_id = criar(motor_proprio, cenarios, config)
    feita = continuar(motor_proprio, execucao_id, concorrencia=1)
    assert (feita.estado, feita.concluidas) == ("concluida", len(posicoes))

    def falhar(n):
        def responder(mensagem):
            raise RuntimeError("z" * (LIMITE_ERRO - 14 - n) + f"{dado} zz")

        return lambda *_: AgenteLocal(responder)

    for n in posicoes:
        config = ConfigExecucao({"A": LadoConfig("m:f")})
        so_erro = criar(motor_proprio, [curto("erro")], config, fabrica=falhar(n))
        assert continuar(motor_proprio, so_erro, fabrica=falhar(n)).estado == "concluida"

    assert vazados(tudo_que_esta_gravado(motor_proprio)) == set()
    with Session(motor_proprio) as sessao:
        conversas = sessao.scalars(select(Conversa)).all()
        textos = [v.evidencia for c in conversas for v in c.vereditos]
        julgados = {(v.criterio_id, v.resultado) for c in conversas for v in c.vereditos}
        textos += [c.erro for c in conversas if c.erro]
        textos += [s["trecho"] for c in conversas for s in c.simulador_invalido or ()]
        estados = [c.estado_final for c in conversas if c.estado_final]
    assert len(textos) >= 7 * len(posicoes)
    assert julgados == {
        ("e", "falhou"),
        ("x", "falhou"),
        ("f", "falhou"),
        ("t", "passou"),
        ("respondeu", "falhou"),
    }
    for texto in textos:
        limpo = re.sub(r"\[CPF\]( \(2\))?|turno \d", "", texto)
        assert not re.search(r"\d|\[(?!E-MAIL\])", limpo), texto
    assert len(estados) == len(posicoes)
    for final in estados:
        # As duas pessoas continuam lá, cada uma com o seu valor.
        assert final["x"] == {"[CPF]": "a", "[CPF] (2)": "b"}
        assert final["y"]["[CPF] (2)"] == {"[E-MAIL]": "d"}


def test_conversa_interrompida_e_retomada_nao_deixa_dado_pessoal(
    motor_proprio, cliente_llm, monkeypatch
):
    """As chamadas da tentativa cortada ficam gravadas, com o modelo que cada um informou."""
    monkeypatch.setattr("crivo.conversa.ESPERAS", (0.01, 0.01))
    modelo = f"modelo de {CPFS['modelo']}"
    falha = ["cair"]

    def falar(pedido):
        if len(pedido.json["messages"]) == 2 and falha == ["cair"]:
            falha.append("descartada")
            texto = f"não é JSON: {CPFS['fala_descartada']}"
            return chat(texto, modelo=modelo, entrada=900)
        if len(pedido.json["messages"]) > 2 and "voltou" not in falha:
            return chat("cortado", modelo=modelo, entrada=1)  # leu quase nada: para a execução
        return fala_com_dados(pedido) | {"model": modelo}

    def atender(pedido):
        return resposta_com_dados() | {"uso": {"modelo": modelo, "tokens_entrada": 9}}

    config = ConfigExecucao(
        {"A": http(cliente_llm(atender).url)},
        precos=PRECOS,
        simulador=simular(cliente_llm(falar)),
    )
    execucao_id = criar(motor_proprio, [curto("c", criterios=CRITERIOS_DE_DADO)], config)
    parada = continuar(motor_proprio, execucao_id)
    assert (parada.estado, parada.concluidas) == ("interrompida", 0)
    assert vazados(tudo_que_esta_gravado(motor_proprio)) == set()

    falha.append("voltou")
    assert continuar(motor_proprio, execucao_id).estado == "concluida"
    assert vazados(tudo_que_esta_gravado(motor_proprio)) == set()
    with Session(motor_proprio) as sessao:
        chamadas = sessao.execute(
            select(Chamada.tentativa, Chamada.papel, Chamada.estado, Chamada.modelo)
            .where(Chamada.modelo.contains("[CPF]"))
            .order_by(Chamada.id)
        ).all()
    assert list(map(tuple, chamadas)) == [
        (1, "simulador", "falhou", "modelo de [CPF]"),
        (1, "simulador", "concluida", "modelo de [CPF]"),
        (1, "agente", "concluida", "modelo de [CPF]"),
        (2, "simulador", "concluida", "modelo de [CPF]"),
        (2, "agente", "concluida", "modelo de [CPF]"),
        (2, "simulador", "concluida", "modelo de [CPF]"),
        # O primeiro "satisfeito" ainda chega ao agente; o segundo encerra.
        (2, "agente", "concluida", "modelo de [CPF]"),
        (2, "simulador", "concluida", "modelo de [CPF]"),
    ]


@pytest.mark.parametrize("resposta", [{"pagina": "outra coisa"}, ["lista"], chat("nada")])
def test_cliente_que_nunca_fala_para_a_execucao_cedo(
    motor_proprio, lanchonete, cliente_llm, resposta
):
    servidor = cliente_llm(lambda pedido: resposta)
    simulador = simular(servidor, CLIENTE_PAGO)
    lados = {"A": openai(lanchonete)}
    config = ConfigExecucao(lados, precos=PRECOS, teto=D(1000), simulador=simulador)
    execucao_id = criar(motor_proprio, CENARIOS, config)
    parada = continuar(motor_proprio, execucao_id, concorrencia=1)
    assert (parada.estado, parada.concluidas) == ("interrompida", 3)
    assert "nenhuma fala válida em 3 conversas" in parada.motivo
    # Três tentativas por conversa, cada uma com o pior caso debitado: o custo é desconhecido.
    assert len(servidor.pedidos) == 9
    assert estado(motor_proprio, execucao_id)[2:] == (9 * D("3.5"), 0)
    # As perdidas não voltam para a fila, e a retomada avança.
    assert continuar(motor_proprio, execucao_id, concorrencia=1).concluidas == 6


def test_cliente_que_ja_falou_nao_para_a_execucao(motor_proprio, lanchonete, cliente_llm):
    falar = pela_persona(CENARIOS)
    boa = sorted(CENARIOS, key=lambda c: c.id)[0]

    def responder(pedido):
        instrucao = persona(pedido.json["messages"][0]["content"])
        return chat(falar(pedido) if instrucao == persona(_instruir(boa)) else "nada")

    simulador = simular(cliente_llm(responder))
    config = ConfigExecucao({"A": http(lanchonete)}, precos=PRECOS, simulador=simulador)
    execucao_id = criar(motor_proprio, CENARIOS, config)
    resumo = continuar(motor_proprio, execucao_id, concorrencia=1)
    assert (resumo.estado, resumo.concluidas) == ("concluida", 20)


CONTINUAR = """
import os, sys, uuid
from crivo.banco.conexao import criar_motor
from crivo.execucao import continuar
print(os.getpid(), flush=True)
continuar(criar_motor(os.environ["CRIVO_BANCO_URL"]), uuid.UUID(sys.argv[1]), concorrencia=8)
"""


def test_morte_do_processo_nao_repete_conversa_nem_perde_custo(
    motor_proprio, banco_proprio, cliente_llm, esperar
):
    def atender(pedido):
        time.sleep(0.03)
        return resposta_com_dados()

    def falar(pedido):
        time.sleep(0.03)
        return fala_com_dados(pedido) | {
            "model": "pago",
            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 250_000},
        }

    agente, cliente = cliente_llm(atender), cliente_llm(falar)
    config = ConfigExecucao(
        {"A": remoto(ConfigHttp(agente.url), modelo="livre")},
        repeticoes=10,
        teto=D(1000),
        precos=PRECOS,
        simulador=simular(cliente, CLIENTE_PAGO),
    )
    cenarios = [curto(f"c{i}", criterios=CRITERIOS_DE_DADO) for i in range(6)]
    execucao_id = criar(motor_proprio, cenarios, config)

    def conversas() -> dict[int, str]:
        consulta = """
            SELECT c.tarefa_id, to_jsonb(c)::text
                || (SELECT jsonb_agg(to_jsonb(t) ORDER BY t.id) FROM turno t
                    WHERE t.conversa_id = c.id)::text
                || (SELECT jsonb_agg(to_jsonb(v) ORDER BY v.id) FROM veredito v
                    WHERE v.conversa_id = c.id)::text
            FROM conversa c
        """
        with motor_proprio.connect() as conexao:
            linhas = conexao.execute(text(consulta)).all()
        assert len(linhas) == len(dict(map(tuple, linhas)))
        return dict(map(tuple, linhas))

    def atendidas() -> Counter[int]:
        """Pedidos que o agente recebeu de cada tarefa."""
        return Counter(int(p.json["conversa_id"].split(":")[1]) for p in agente.pedidos if p.corpo)

    processo = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", CONTINUAR, str(execucao_id)],
        env=os.environ | {"CRIVO_BANCO_URL": banco_proprio},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        # No Windows, o python do ambiente virtual é um lançador: morre quem escreveu o PID.
        pid = int(processo.stdout.readline())
        esperar(lambda: len(conversas()) >= 15)
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    finally:
        processo.kill()
        processo.communicate(timeout=10)
    time.sleep(0.2)  # os servidores terminam de anotar o que já tinham recebido
    antes, atendidas_antes = conversas(), atendidas()
    assert 15 <= len(antes) < 60
    assert estado(motor_proprio, execucao_id)[0] == "rodando"
    assert vazados(tudo_que_esta_gravado(motor_proprio)) == set()

    resumo = continuar(motor_proprio, execucao_id, concorrencia=8)
    assert (resumo.estado, resumo.concluidas) == ("concluida", 60)
    depois = conversas()
    assert len(depois) == 60
    assert antes.items() <= depois.items()
    assert {t: atendidas()[t] for t in antes} == {t: atendidas_antes[t] for t in antes}
    assert vazados(tudo_que_esta_gravado(motor_proprio)) == set()

    with Session(motor_proprio) as sessao:
        chamadas = sessao.execute(
            select(Chamada.estado, Chamada.custo, Chamada.debitado).where(
                Chamada.papel == "simulador"
            )
        ).all()
    # Quem recebeu um pedido pode ter cobrado: cada um tem o seu débito, cheio se ficou órfão.
    assert len(chamadas) >= len(cliente.pedidos)
    assert {tuple(c) for c in chamadas} <= {("concluida", D(2), D(2)), ("orfa", None, D("3.5"))}
    assert "orfa" in tudo_que_esta_gravado(motor_proprio)  # a morte pegou chamadas no meio
    gasto, reservado = estado(motor_proprio, execucao_id)[2:]
    assert (gasto, reservado) == (sum(c.debitado for c in chamadas), 0)
