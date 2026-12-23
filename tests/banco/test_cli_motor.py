"""Opções do motor, retomada e resumo, pelo comando real em processos separados."""

import json
import re
import shutil
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from crivo.banco.conexao import config_alembic, criar_motor
from crivo.banco.fila import trava_execucao
from crivo.banco.modelos import Conversa, Execucao, ExecucaoLado
from crivo.cenarios import carregar_conjunto
from crivo.cli import app
from crivo.cli_ptbr import executar_app
from crivo.execucao import ConfigExecucao, LadoConfig, criar

LANCHONETE = Path(__file__).parents[2] / "cenarios" / "lanchonete"
SIMPLES = LANCHONETE / "pedido-simples.yaml"
ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"

FASE_1 = """
    INSERT INTO cenario_versao (cenario_id, numero, hash, conteudo) VALUES ('a', 1, 'h', '{{}}');
    INSERT INTO execucao (id, agente, rotulo, modo, semente, estado, criada_em, terminada_em)
    VALUES ('{id}', 'm:um', 'r', 'simulado', 1, 'concluida', '2026-01-01Z', '2026-01-02Z');
    INSERT INTO conversa
        (id, execucao_id, cenario_versao_id, ordem, semente, encerramento, estado_final)
    SELECT gen_random_uuid(), '{id}', id, 0, 1, 'satisfeito', '{{}}' FROM cenario_versao;
"""


@pytest.fixture
def pasta(tmp_path):
    """Cinco cenários curtos: o cliente fala `caso N` e aceita a primeira resposta."""
    pasta = tmp_path / "cenarios"
    pasta.mkdir()
    for n in range(5):
        dados = {
            "id": f"c{n}",
            "persona": {"nome": "Pessoa Fictícia", "descricao": "Direta."},
            "objetivo": "Receber uma resposta.",
            "limite_turnos": 3,
            "criterios": [{"id": "respondeu", "tipo": "texto", "contem": "ok"}],
            "roteiro": {
                "abertura": [f"caso {n}"],
                "respostas": [{"quando": ["ok"], "falas": ["valeu"], "encerra": "satisfeito"}],
            },
        }
        # Todo JSON simples também é YAML.
        (pasta / f"c{n}.yaml").write_text(json.dumps(dados), encoding="utf-8")
    return pasta


@pytest.fixture
def agente(tmp_path):
    """Grava uma função `f` em um módulo ao lado de onde o comando roda."""

    def _agente(corpo: str, modulo: str = "agente_teste") -> str:
        codigo = "import time\nfrom crivo.contratos import RespostaAgente, Uso\n"
        codigo += f"def f(mensagem, contexto):\n    {corpo}\n"
        (tmp_path / f"{modulo}.py").write_text(codigo, encoding="utf-8")
        return f"{modulo}:f"

    return _agente


@pytest.fixture
def precos(tmp_path):
    """Um milhão de tokens de entrada a 1,50, e um de saída a 2: 3,50 por chamada."""
    arquivo = tmp_path / "precos.yaml"
    arquivo.write_text(
        "moeda: BRL\nmodelos:\n"
        "  pago: {entrada_por_milhao: 1.5, saida_por_milhao: 2}\n"
        "  livre: {entrada_por_milhao: 0, saida_por_milhao: 0}\n",
        encoding="utf-8",
    )
    return arquivo


@pytest.fixture
def pago(agente, precos):
    """Opções de um agente que gasta exatamente o pior caso, 3,50, em cada conversa."""
    corpo = "return RespostaAgente('ok', uso=Uso('pago', 1_000_000, 1_000_000))"
    maximos = ("--max-entrada", 1_000_000, "--max-saida", 1_000_000)
    return ("--agente", agente(corpo), "--modelo", "pago", "--precos", precos, *maximos)


@pytest.fixture
def recusado(banco_url, monkeypatch, capsys, tmp_path):
    """Chama `rodar` neste processo, que é mais rápido, e confere que nada foi gravado."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRIVO_BANCO_URL", banco_url)

    def _recusado(*opcoes: object) -> str:
        antes = quantas_execucoes(banco_url)
        assert executar_app(app, ["rodar", str(LANCHONETE), *map(str, opcoes)]) == 2
        assert quantas_execucoes(banco_url) == antes
        saida = capsys.readouterr()
        assert saida.out == ""
        return saida.err

    return _recusado


def saiu(processo, codigo: int) -> str:
    """Confere o código de saída e devolve a saída de erro."""
    assert processo.returncode == codigo, processo.stdout + processo.stderr
    assert "Traceback" not in processo.stderr
    return processo.stderr


def id_mostrado(processo) -> str:
    return re.search(rf"^Execução: ({ID})$", processo.stdout, re.M)[1]


def consultar(url: str, *consultas) -> list:
    motor = criar_motor(url)
    try:
        with Session(motor) as sessao:
            return [sessao.scalar(consulta) for consulta in consultas]
    finally:
        motor.dispose()


# Iguais quando cada tarefa tem uma conversa só.
CONVERSAS_E_TAREFAS = (
    select(func.count()).select_from(Conversa),
    select(func.count(Conversa.tarefa_id.distinct())),
)


def executar_sql(url: str, comando: str) -> None:
    motor = criar_motor(url)
    with motor.begin() as conexao:
        conexao.exec_driver_sql(comando)
    motor.dispose()


def quantas_execucoes(url: str) -> int:
    return consultar(url, select(func.count()).select_from(Execucao))[0]


@pytest.mark.parametrize(
    ("opcao", "valor", "trecho"),
    [
        ("--concorrencia", "0", "de 1 a 16"),
        ("--concorrencia", "17", "de 1 a 16"),
        ("--tempo-limite", "0", "de 1 a 600"),
        ("--tempo-limite", "1.5", "de 1 a 600"),
        ("--repeticoes", "0", "de 1 a 50"),
        ("--repeticoes", "1_0", "de 1 a 50"),
        ("--teto", "abc", "maior que zero"),
        ("--teto", "NaN", "maior que zero"),
        ("--teto", "-1", "maior que zero"),
        ("--teto", "0,00", "maior que zero"),
        ("--teto", "1.000,50", "como 1000,50"),
        ("--teto", "1.000", "escreva 1000 ou 1,0000"),
    ],
)
def test_valor_recusado_cita_a_opcao_e_nao_grava(recusado, opcao, valor, trecho):
    mensagem = recusado(opcao, valor)
    assert f"valor inválido para '{opcao}'" in mensagem
    assert trecho in mensagem


@pytest.mark.parametrize(
    ("opcoes", "trechos"),
    [
        (["--modelo", "novo"], ["modelo novo não tem preço", "--precos"]),
        (["--modelo", "novo", "--precos", "precos.yaml"], ["modelo novo não", "em precos.yaml"]),
        (["--modelo", "pago", "--precos", "precos.yaml"], ["o teto", "tokens de entrada, o máx"]),
        (["--modelo", "livre", "--precos", "nenhum.yaml"], ["nenhum.yaml"]),
        (["--modelo-b", "livre", "--precos", "precos.yaml"], ["'--modelo-b'", "--agente-b"]),
        (["--max-saida", 10], ["máximos de tokens exigem", "modelo"]),
        (["--max-entrada", 0], ["'--max-entrada'", "de 1 a"]),
    ],
)
def test_modelo_sem_o_que_precisa_nao_grava(recusado, precos, opcoes, trechos):
    mensagem = recusado(*opcoes)
    for trecho in trechos:
        assert trecho in mensagem


def test_modelo_b_usa_o_da_primeira_se_nao_for_informado(crivo, banco_proprio, pasta, precos):
    base = ("rodar", pasta, "--agente-b", "crivo.demo.lanchonete:responder", "--precos", precos)
    saiu(crivo(*base, "--modelo", "livre", url=banco_proprio), 0)
    lados = select(func.count()).select_from(ExecucaoLado).where(ExecucaoLado.modelo == "livre")
    assert consultar(banco_proprio, lados) == [2]


@pytest.mark.parametrize("teto", ["17.5", "17,50"])
def test_teto_aceita_ponto_ou_virgula(crivo, banco_proprio, pasta, pago, teto):
    processo = crivo("rodar", pasta, *pago, "--teto", teto, url=banco_proprio)
    saiu(processo, 0)
    assert "Gasto contabilizado: BRL 17,5000; teto: BRL 17,5000" in processo.stdout
    assert "Agente (pago): 5 chamadas" in processo.stdout
    assert "5.000.000 tokens de entrada, 5.000.000 tokens de saída" in processo.stdout


def test_id_aparece_antes_da_primeira_conversa(crivo, banco_proprio, pasta):
    processo = crivo("rodar", pasta, url=banco_proprio)
    saiu(processo, 0)
    primeira = processo.stdout.splitlines()[0]
    assert primeira == f"Execução: {id_mostrado(processo)}"


def test_rodar_termina_com_o_resumo(crivo, banco_proprio, pasta, agente):
    processo = crivo("rodar", pasta, "--agente", agente("return 'ok'"), url=banco_proprio)
    saiu(processo, 0)
    resumo = processo.stdout.partition(f"\nExecução {id_mostrado(processo)}\n")[2]
    assert "Estado: concluída\nConversas: 5 de 5\n" in resumo
    assert "Critérios: 5 passaram, 0 falharam, 0 não avaliáveis" in resumo
    assert "custo não informado" in resumo
    assert processo.stdout.endswith("não mede qualidade de LLM.\n")


def test_com_repeticoes_cada_linha_diz_qual(crivo, banco_proprio, pasta):
    processo = crivo("rodar", pasta, "--repeticoes", 2, url=banco_proprio)
    saiu(processo, 0)
    linhas = re.findall(r"^(c\d) \(versão 1\), repetição (\d), encerr", processo.stdout, re.M)
    assert sorted(linhas) == [(f"c{n}", r) for n in range(5) for r in "12"]


def test_a_x_b_com_repeticoes_e_lido_sem_ambiguidade(crivo, banco_proprio, pasta, agente):
    boa, ruim = agente("return 'ok'", "boa"), agente("return 'não sei'", "ruim")
    opcoes = ("--agente", boa, "--agente-b", ruim, "--repeticoes", 2)
    processo = crivo("rodar", pasta, *opcoes, url=banco_proprio)
    saiu(processo, 0)
    vistas = re.findall(
        r"^(c\d) \(versão 1\), agente versão ([AB]), repetição (\d), encerramento: \w+\n"
        r"  (PASSOU|FALHOU) respondeu$",
        processo.stdout,
        re.M,
    )
    esperadas = [
        (f"c{n}", lado, r, resultado)
        for n in range(5)
        for lado, resultado in (("A", "PASSOU"), ("B", "FALHOU"))
        for r in "12"
    ]
    assert sorted(vistas) == esperadas
    assert "Pares completos: 10 de 10" in processo.stdout
    assert "Versão A: boa:f\n  Critérios: 10 passaram, 0 falharam" in processo.stdout
    assert "Versão B: ruim:f\n  Critérios: 0 passaram, 10 falharam" in processo.stdout


def test_resumo_diz_o_que_nao_foi_informado(crivo, banco_proprio):
    rodada = crivo("rodar", SIMPLES, url=banco_proprio)
    processo = crivo("resumo", id_mostrado(rodada), url=banco_proprio)
    assert saiu(processo, 0) == ""
    # O mesmo texto que rodar já tinha mostrado.
    assert processo.stdout in rodada.stdout
    assert "custo não informado" in processo.stdout
    assert "tokens não informados" in processo.stdout
    assert "latência: mediana" in processo.stdout


def test_resumo_da_execucao_migrada_da_fase_1(crivo, motor_vazio):
    execucao = "00000000-0000-0000-0000-000000000001"
    with motor_vazio.begin() as conexao:
        command.upgrade(config_alembic(conexao), "0001")
        conexao.exec_driver_sql(FASE_1.format(id=execucao))
    url = motor_vazio.url.render_as_string(hide_password=False)
    assert "crivo banco migrar" in saiu(crivo("resumo", execucao, url=url), 2)
    saiu(crivo("banco", "migrar", url=url), 0)
    processo = crivo("resumo", execucao, url=url)
    saiu(processo, 0)
    assert "Rótulo: r\nEstado: concluída\nConversas: 1 de 1\n" in processo.stdout
    assert "Gasto contabilizado: não informado" in processo.stdout


def test_resumo_recusa_id_malformado_ou_inexistente(crivo, banco_url):
    assert "não é um id de execução" in saiu(crivo("resumo", "abc", url=banco_url), 2)
    ausente = "00000000-0000-0000-0000-000000000009"
    assert "não existe" in saiu(crivo("resumo", ausente, url=banco_url), 2)


def test_retomar_termina_sem_os_arquivos_dos_cenarios(crivo, banco_proprio, pasta, agente):
    # Uma restrição real no banco recusa a terceira conversa.
    executar_sql(banco_proprio, "ALTER TABLE conversa ADD CONSTRAINT teste CHECK (ordem < 2)")
    opcoes = ("--agente", agente("return 'ok'"), "--concorrencia", 1)
    parada = crivo("rodar", pasta, *opcoes, url=banco_proprio)
    mensagem = saiu(parada, 2)
    execucao = id_mostrado(parada)
    assert "ficou como interrompida. Erro no Crivo: IntegrityError." in mensagem
    assert mensagem.endswith(f"\n  crivo retomar {execucao} --concorrencia 1\n")
    executar_sql(banco_proprio, "ALTER TABLE conversa DROP CONSTRAINT teste")
    shutil.rmtree(pasta)

    processo = crivo("retomar", execucao, url=banco_proprio)
    saiu(processo, 0)
    assert processo.stdout.startswith("Conversas já concluídas: 2. Faltam: 3.\n")
    assert processo.stdout.count("encerramento: satisfeito") == 3
    assert "Estado: concluída\nConversas: 5 de 5\n" in processo.stdout
    assert consultar(banco_proprio, *CONVERSAS_E_TAREFAS) == [5, 5]

    mensagem = saiu(crivo("retomar", execucao, url=banco_proprio), 2)
    assert "já está concluída" in mensagem


def test_pausa_por_teto_e_retomada_com_teto_maior(crivo, banco_proprio, pasta, pago):
    # Cabem duas conversas de 3,50.
    opcoes = ("--teto", "7,00", "--concorrencia", 16)
    pausada = crivo("rodar", pasta, *pago, *opcoes, url=banco_proprio)
    mensagem = saiu(pausada, 2)
    execucao = id_mostrado(pausada)
    assert "ficou como pausada por teto" in mensagem
    assert "Conversas já gravadas: 2 de 5." in mensagem
    comando = f"crivo retomar {execucao} --concorrencia 16 --teto VALOR"
    assert mensagem.endswith(f"\n  {comando}\n")
    assert "Gasto contabilizado: BRL 7,0000; teto: BRL 7,0000" in pausada.stdout
    resumo = crivo("resumo", execucao, url=banco_proprio)
    saiu(resumo, 0)
    assert "Estado: pausada por teto" in resumo.stdout

    baixo = saiu(crivo("retomar", execucao, "--teto", 7, url=banco_proprio), 2)
    assert "maior que o gasto atual" in baixo
    argumentos = comando.replace("VALOR", "17,50").split()[1:]
    processo = crivo(*argumentos, url=banco_proprio)
    saiu(processo, 0)
    assert "Conversas já concluídas: 2. Faltam: 3." in processo.stdout
    assert "Gasto contabilizado: BRL 17,5000; teto: BRL 17,5000" in processo.stdout
    assert consultar(banco_proprio, *CONVERSAS_E_TAREFAS) == [5, 5]


@pytest.mark.parametrize(
    ("erro", "codigo", "trecho"),
    [
        (KeyboardInterrupt(), 130, "Interrompido."),
        (OperationalError("SELECT segredo", {}, Exception("senha")), 2, "Falha no banco"),
    ],
)
def test_parada_sem_resumo_tambem_diz_como_continuar(
    banco_url, monkeypatch, capsys, tmp_path, erro, codigo, trecho
):
    # O Ctrl+C e a queda de verdade são testados com o motor; aqui, só o que a CLI diz.
    def quebrar(*_, **__):
        raise erro

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRIVO_BANCO_URL", banco_url)
    monkeypatch.setattr("crivo.cli.continuar", quebrar)
    assert executar_app(app, ["rodar", str(LANCHONETE)]) == codigo
    saida = capsys.readouterr()
    execucao = re.search(ID, saida.out)[0]
    assert trecho in saida.err
    assert saida.err.endswith(f"Para continuar:\n  crivo retomar {execucao}\n")
    assert "segredo" not in saida.err
    assert "senha" not in saida.err


def test_retomar_recusa_id_malformado_inexistente_ou_em_uso(crivo, banco_url):
    assert "não é um id de execução" in saiu(crivo("retomar", "abc", url=banco_url), 2)
    ausente = "00000000-0000-0000-0000-000000000009"
    assert "não existe" in saiu(crivo("retomar", ausente, url=banco_url), 2)
    motor = criar_motor(banco_url)
    config = ConfigExecucao({"A": LadoConfig("crivo.demo.lanchonete:responder")})
    cenarios = carregar_conjunto(LANCHONETE)
    execucao = criar(motor, cenarios, config)
    with trava_execucao(motor, execucao):
        mensagem = saiu(crivo("retomar", execucao, url=banco_url), 2)
        assert "já está rodando em outro processo" in mensagem
        assert f"crivo resumo {execucao}" in mensagem
        # O resumo não disputa a trava.
        processo = crivo("resumo", execucao, url=banco_url)
        saiu(processo, 0)
        assert f"Resultado parcial: 0 de {len(cenarios)} conversas" in processo.stdout
    motor.dispose()


@pytest.mark.parametrize(("concorrencia", "pausa"), [(1, 0.3), (5, 1.5)])
def test_concorrencia_e_a_pedida(
    crivo, banco_proprio, pasta, agente, tmp_path, concorrencia, pausa
):
    corpo = (
        f"inicio = time.time(); time.sleep({pausa})\n"
        "    with open('tempo-' + str(contexto.semente), 'w') as f:\n"
        "        print(inicio, time.time(), file=f)\n"
        "    return 'ok'"
    )
    opcoes = ("--agente", agente(corpo), "--concorrencia", concorrencia)
    saiu(crivo("rodar", pasta, *opcoes, url=banco_proprio), 0)
    tempos = [tuple(map(float, a.read_text().split())) for a in tmp_path.glob("tempo-*")]
    assert len(tempos) == 5
    # Em cada início, quantas respostas estavam em andamento.
    assert max(sum(i <= t < f for i, f in tempos) for t, _ in tempos) == concorrencia


def test_agente_que_trava_ou_imprime_nao_atrapalha_os_demais(crivo, banco_proprio, pasta, agente):
    referencia = agente("print('RUÍDO'); time.sleep(60 * ('caso 2' in mensagem)); return 'ok'")
    processo = crivo("rodar", pasta, "--agente", referencia, "--tempo-limite", 1, url=banco_proprio)
    saiu(processo, 0)
    assert "c2 (versão 1), encerramento: erro_agente" in processo.stdout
    assert processo.stdout.count("encerramento: satisfeito") == 4
    assert "RUÍDO" not in processo.stdout
    assert "RUÍDO" in processo.stderr
