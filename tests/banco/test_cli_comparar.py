"""O comando `comparar` e `rodar --comparar`: códigos de saída, tela e arquivos."""

import json
import re
import shutil
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from crivo import cli, clientes_medidos
from crivo.avisos import AVISO, AVISO_LLM
from crivo.banco.modelos import Base, Conversa, Execucao, Tarefa, Veredito
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import Cenario
from crivo.cli import app
from crivo.cli_ptbr import executar_app
from crivo.clientes_medidos import ClienteMedido
from crivo.config_remota import carregar_simulador
from crivo.execucao import MOTIVO_USUARIO, ResumoExecucao
from crivo.participantes import simulador_para_json
from crivo.regra import RegraComparacao, para_json

LANCHONETE = Path(__file__).parents[2] / "cenarios" / "lanchonete"
SIMPLES = LANCHONETE / "pedido-simples.yaml"
BOA = "crivo.demo.lanchonete:responder"
REGRA = para_json(RegraComparacao())
SIMULADOR = {
    "modelo": "ficticio-1",
    "temperatura": 0.7,
    "contexto": 8192,
    "raciocinio": None,
    "versao_prompt": "cliente@1",
    "versao_verificador": "simulador@1",
}
MEDIDO = ClienteMedido(**SIMULADOR, medido_em="2026-12-24", execucoes=())


@pytest.fixture
def aqui(banco_url, monkeypatch, capsys, tmp_path):
    """Chama o comando neste processo, que é mais rápido. Devolve código, saída e erro."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRIVO_BANCO_URL", banco_url)

    def _aqui(*argumentos: object) -> tuple[int, str, str]:
        codigo = executar_app(app, [*map(str, argumentos)])
        return codigo, *capsys.readouterr()

    return _aqui


@pytest.fixture(scope="module")
def cenarios() -> list[Cenario]:
    return [
        Cenario.model_validate(
            {
                "id": f"cli-comparar-{n:02}",
                "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
                "objetivo": "Pedir dois x-salada.",
                "limite_turnos": 10,
                "criterios": [
                    {"id": "respondeu", "tipo": "texto", "contem": "ok", "critico": n < 1}
                ],
            }
        )
        for n in range(50)
    ]


@pytest.fixture
def gravar(motor, cenarios):
    """Uma conversa por cenário e lado. `falham` traz os cenários em que B reprova."""

    def _gravar(
        quantos=50,
        *,
        falham=(),
        pendentes=(),
        lados="AB",
        evidencia="texto fictício",
        agentes=("bot:um", "bot:dois"),
        **campos,
    ) -> uuid.UUID:
        with Session(motor) as sessao, sessao.begin():
            dados = {
                "lados": {
                    lado: DadosLado(agente) for lado, agente in zip(lados, agentes, strict=False)
                },
                "rotulo": None,
                "semente": 42,
                "regra": REGRA,
            }
            execucao = criar_execucao(sessao, **dados | campos)
            execucao.estado = "interrompida" if pendentes else "concluida"
            for posicao, cenario in enumerate(cenarios[:quantos]):
                versao = registrar_versao(sessao, cenario).id
                for lado in lados:
                    comum = {
                        "execucao_id": execucao.id,
                        "cenario_versao_id": versao,
                        "ordem": 2 * posicao + (lado == "B"),
                        "semente": 7,
                    }
                    pendente = posicao in pendentes
                    tarefa = Tarefa(
                        lado=lado,
                        repeticao=1,
                        estado="pendente" if pendente else "concluida",
                        tentativa=1,
                        **comum,
                    )
                    sessao.add(tarefa)
                    sessao.flush()
                    if pendente:
                        continue
                    falhou = lado == lados[-1] and posicao in falham
                    veredito = Veredito(
                        criterio_id="respondeu",
                        tipo="texto",
                        avaliador_versao="texto@1",
                        resultado="falhou" if falhou else "passou",
                        evidencia=evidencia,
                    )
                    sessao.add(
                        Conversa(
                            tarefa_id=tarefa.id,
                            tentativa=1,
                            encerramento="satisfeito",
                            vereditos=[veredito],
                            **comum,
                        )
                    )
            return execucao.id

    return _gravar


def retrato(motor) -> dict[str, list]:
    """Todas as linhas de todas as tabelas."""
    with motor.connect() as conexao:
        return {
            tabela.name: sorted(map(repr, conexao.execute(tabela.select())))
            for tabela in Base.metadata.sorted_tables
        }


def curto(execucao: uuid.UUID) -> str:
    return str(execucao)[:8]


@pytest.mark.parametrize(
    ("campos", "codigo", "motivos", "titulo"),
    [
        ({}, 0, [], "Resultado: sem regressão relevante"),
        ({"falham": range(5, 15)}, 1, [], "Resultado: a versão B piorou"),
        (
            {"quantos": 5},
            2,
            ["poucos_cenarios", "intervalo_largo"],
            "Resultado: não dá para afirmar",
        ),
        # Só pela média, com essa margem, B seria aprovada.
        (
            {"falham": [0], "regra": para_json(RegraComparacao(margem_pp=15))},
            2,
            ["falha_critica"],
            "Falhas críticas: 1 (1 nova)",
        ),
    ],
)
def test_cada_veredito_no_comando_real(
    crivo, motor, banco_url, tmp_path, gravar, campos, codigo, motivos, titulo
):
    execucao = gravar(**campos)
    antes = retrato(motor)
    processo = crivo("comparar", execucao, "--relatorio", "saida/nova", url=banco_url)
    assert processo.returncode == codigo, processo.stdout + processo.stderr
    assert processo.stderr == ""
    assert titulo in processo.stdout.splitlines()
    assert AVISO in processo.stdout
    assert retrato(motor) == antes

    pasta = tmp_path / "saida" / "nova"
    nome = f"comparacao-{curto(execucao)}"
    assert sorted(a.name for a in pasta.iterdir()) == [f"{nome}.json", f"{nome}.md"]
    assert f"Relatório: {Path('saida/nova') / nome}.md" in processo.stdout
    dados = json.loads((pasta / f"{nome}.json").read_text(encoding="utf-8"))
    assert (dados["motivos"], dados["codigo"]) == (motivos, codigo)
    assert dados["aviso"] == AVISO
    assert AVISO in (pasta / f"{nome}.md").read_text(encoding="utf-8")


def test_duas_execucoes_e_repetir_da_os_mesmos_arquivos(aqui, gravar, tmp_path):
    base, nova = gravar(lados="A"), gravar(lados="A", falham=range(5, 15))
    lidos = []
    for _ in range(2):
        assert aqui("comparar", base, nova, "--relatorio", "r")[0] == 1
        lidos.append({a.name: a.read_bytes() for a in (tmp_path / "r").iterdir()})
    nome = f"comparacao-{curto(base)}-{curto(nova)}"
    assert set(lidos[0]) == {f"{nome}.md", f"{nome}.json"}
    assert lidos[0] == lidos[1]
    assert "momentos diferentes" in lidos[0][f"{nome}.md"].decode()


def test_sem_relatorio_nada_e_gravado(aqui, gravar, tmp_path):
    codigo, saida, erro = aqui("comparar", gravar())
    assert (codigo, erro) == (0, "")
    assert "Relatório" not in saida
    assert list(tmp_path.iterdir()) == []


def recusado(resposta: tuple[int, str, str], pasta: Path) -> str:
    """Erro sai com 3, que não é regressão nem falta de conclusão, e sem relatório."""
    codigo, saida, erro = resposta
    assert (codigo, saida) == (3, ""), erro
    assert "Erro: " in erro
    assert "Traceback" not in erro
    assert not list(pasta.glob("**/comparacao-*"))
    return erro


def test_execucoes_incompativeis_dizem_o_que_difere(aqui, gravar, tmp_path):
    base, nova = gravar(lados="A"), gravar(49, lados="A", semente=43)
    erro = recusado(aqui("comparar", base, nova, "--relatorio", "r"), tmp_path)
    assert "- só na base: `cli-comparar-49`" in erro
    assert "- semente: 42 na base e 43 na nova" in erro


def test_id_errado_e_execucao_que_nao_existe(aqui, tmp_path):
    assert "não é um id de execução" in recusado(aqui("comparar", "abc"), tmp_path)
    assert "'BASE'" in recusado(aqui("comparar"), tmp_path)
    assert "opção inexistente" in recusado(aqui("comparar", "--margem", "5"), tmp_path)
    assert "não existe" in recusado(aqui("comparar", uuid.uuid4()), tmp_path)


def test_um_lado_so_pede_a_segunda_execucao(aqui, gravar, tmp_path):
    erro = recusado(aqui("comparar", gravar(2, lados="A")), tmp_path)
    assert "Informe também a segunda execução" in erro


def test_banco_fora_do_ar_nao_parece_regressao(aqui, monkeypatch, tmp_path):
    monkeypatch.setenv("CRIVO_BANCO_URL", "postgresql+psycopg://crivo:segredo@127.0.0.1:1/crivo")
    erro = recusado(aqui("comparar", uuid.uuid4()), tmp_path)
    assert "docker compose up" in erro
    assert "segredo" not in erro


def test_falha_nao_prevista_nao_parece_regressao(aqui, gravar, monkeypatch, tmp_path):
    def quebrar(entrada):
        raise RuntimeError("dado do cliente")

    monkeypatch.setattr(cli, "calcular", quebrar)
    erro = recusado(aqui("comparar", gravar(2)), tmp_path)
    assert "falha inesperada (RuntimeError em test_cli_comparar.py" in erro
    assert "dado do cliente" not in erro


def test_pasta_em_que_nao_se_grava(aqui, gravar, tmp_path):
    (tmp_path / "ocupado").write_text("", encoding="utf-8")
    codigo, _, erro = aqui("comparar", gravar(), "--relatorio", "ocupado")
    assert codigo == 3
    assert "Erro: Não foi possível gravar" in erro
    assert [a.name for a in tmp_path.iterdir()] == ["ocupado"]


def test_corte_no_meio_da_gravacao_preserva_o_relatorio_antigo(aqui, gravar, monkeypatch, tmp_path):
    execucao = gravar()
    aqui("comparar", execucao, "--relatorio", "r")
    antes = {a.name: a.read_bytes() for a in (tmp_path / "r").iterdir()}

    def falhar(self, destino):
        raise PermissionError

    monkeypatch.setattr(Path, "replace", falhar)
    assert aqui("comparar", execucao, "--relatorio", "r")[0] == 3
    assert {a.name: a.read_bytes() for a in (tmp_path / "r").iterdir()} == antes


def test_execucao_parada_diz_quanto_falta_e_nenhum_numero(aqui, gravar, tmp_path):
    execucao = gravar(pendentes=[3, 4], falham=range(5, 15))
    codigo, saida, _ = aqui("comparar", execucao, "--relatorio", "r")
    assert codigo == 2
    assert f"Faltam 4 conversas. Para continuar: crivo retomar {execucao}" in saida
    assert "Diferença" not in saida
    dados = json.loads((tmp_path / "r" / f"comparacao-{curto(execucao)}.json").read_bytes())
    assert (dados["motivos"], dados["diferenca"], dados["lados"]) == (["incompleta"], None, None)


def test_execucao_anterior_a_regra_mostra_numeros_sem_concluir(aqui, gravar):
    codigo, saida, _ = aqui("comparar", gravar(falham=range(5, 15), regra=None))
    assert codigo == 2
    assert "ATENÇÃO. Sem regra: " in saida
    assert "Diferença (B - A): -20,0 pontos percentuais, em 50 cenários" in saida


def test_cliente_por_llm_so_conclui_se_foi_medido(aqui, gravar, monkeypatch, tmp_path):
    execucao = gravar(modo="llm", simulador=SIMULADOR)
    codigo, saida, _ = aqui("comparar", execucao, "--relatorio", "r")
    assert codigo == 2
    assert "ATENÇÃO. Comparação não confiável: " in saida
    assert "Diferença (B - A): 0,0 pontos percentuais, em 50 cenários" in saida
    for arquivo in (tmp_path / "r").iterdir():
        assert AVISO_LLM in arquivo.read_text(encoding="utf-8")
    monkeypatch.setattr(clientes_medidos, "CLIENTES_MEDIDOS", (MEDIDO,))
    codigo, saida, _ = aqui("comparar", execucao)
    assert codigo == 0
    assert AVISO_LLM in saida


def test_texto_da_conversa_nao_comanda_o_ci_nem_o_relatorio(aqui, gravar, tmp_path):
    hostil = "x\n::error::falso\n##[error]falso ##vso[task.complete] <b>` [y](http://exemplo.test)"
    execucao = gravar(falham=[0], evidencia=hostil)
    codigo, saida, _ = aqui("comparar", execucao, "--relatorio", "r")
    assert codigo == 2
    relatorio = (tmp_path / "r" / f"comparacao-{curto(execucao)}.md").read_text(encoding="utf-8")
    dados = (tmp_path / "r" / f"comparacao-{curto(execucao)}.json").read_text(encoding="utf-8")
    for texto in (saida, relatorio, dados):
        assert "falso" in texto
        assert not re.search(r"^\s*::|##\w*\[", texto, re.M)
    assert "Evidência: ``x ::error::falso # #[error]falso" in relatorio


def id_em(saida: str) -> str:
    return re.search(r"^Execução: (\S+)$", saida, re.M)[1]


def quantas_execucoes(motor) -> int:
    with Session(motor) as sessao:
        return sessao.scalar(select(func.count()).select_from(Execucao))


def regra_de(motor, execucao: str) -> dict:
    with Session(motor) as sessao:
        return sessao.get(Execucao, uuid.UUID(execucao)).regra


def test_margem_e_gravada_e_mostrada_antes_da_primeira_conversa(aqui, motor):
    for opcoes, margem, por_extenso in (
        ((), 10, "10 pontos percentuais"),
        (("--margem", 1), 1, "1 ponto percentual"),
        (("--margem", 50), 50, "50 pontos percentuais"),
    ):
        codigo, saida, _ = aqui("rodar", SIMPLES, *opcoes)
        assert codigo == 0
        linhas = saida.splitlines()
        assert linhas[1] == f"Margem da comparação, fixada agora: {por_extenso}."
        assert linhas[2].startswith("pedido-simples (versão ")
        assert regra_de(motor, id_em(saida)) == para_json(RegraComparacao(margem_pp=margem))


@pytest.mark.parametrize(
    ("opcoes", "codigo", "trecho"),
    [
        (("--margem", "0"), 2, "de 1 a 50"),
        (("--margem", "51"), 2, "de 1 a 50"),
        (("--margem", "7.5"), 2, "de 1 a 50"),
        (("--relatorio", "r"), 2, "'--relatorio': exige também --comparar"),
        (("--comparar",), 3, "'--comparar': exige também --agente-b"),
        (("--comparar", "--agente-b", BOA, "--margem", "0"), 3, "de 1 a 50"),
        (("--comparar", "--agente-b", "nao_existe:f"), 3, "Módulo do agente não encontrado"),
        (("--comparar", "--agente-b", BOA, "--modelo", "x"), 3, "não tem preço"),
    ],
)
def test_opcao_recusada_antes_de_gravar(aqui, motor, opcoes, codigo, trecho):
    antes = quantas_execucoes(motor)
    saiu, saida, erro = aqui("rodar", SIMPLES, *opcoes)
    assert (saiu, saida) == (codigo, "")
    assert trecho in erro
    assert quantas_execucoes(motor) == antes


def test_so_rodar_aceita_a_margem(aqui):
    for comando, codigo in (("retomar", 2), ("comparar", 3)):
        saiu, _, erro = aqui(comando, uuid.uuid4(), "--margem", 5)
        assert saiu == codigo
        assert "opção inexistente: '--margem'" in erro


def test_poucos_cenarios_e_avisado_antes_e_a_execucao_segue(aqui, tmp_path):
    codigo, saida, erro = aqui(
        "rodar", SIMPLES, "--agente-b", BOA, "--comparar", "--relatorio", "r"
    )
    assert codigo == 2
    assert erro == (
        "Aviso: a comparação não vai concluir. Ela pede ao menos 50 cenários; faltam 49.\n"
    )
    assert "Conversas: 2 de 2" in saida
    assert "Há só 1 cenário comparável, e a regra pede ao menos 50." in saida
    assert (tmp_path / "r" / f"comparacao-{id_em(saida)[:8]}.md").exists()


def test_sem_comparar_criterio_reprovado_continua_saindo_com_0(aqui, tmp_path):
    (tmp_path / "mudo.py").write_text(
        "from crivo.contratos import RespostaAgente\n"
        "def f(mensagem, contexto):\n    return RespostaAgente('nada')\n",
        encoding="utf-8",
    )
    codigo, saida, erro = aqui("rodar", SIMPLES, "--agente-b", "mudo:f")
    assert (codigo, erro) == (0, "")
    assert "FALHOU" in saida
    assert "Resultado:" not in saida


def test_pausa_por_teto_nao_compara_e_ensina_o_caminho(aqui, tmp_path):
    (tmp_path / "pago.py").write_text(
        "from crivo.contratos import RespostaAgente, Uso\n"
        "def f(mensagem, contexto):\n"
        "    return RespostaAgente('nada', uso=Uso('pago', 1_000_000, 0))\n",
        encoding="utf-8",
    )
    (tmp_path / "precos.yaml").write_text(
        "moeda: BRL\nmodelos:\n  pago: {entrada_por_milhao: 1, saida_por_milhao: 0}\n",
        encoding="utf-8",
    )
    lados = ("--agente", "pago:f", "--agente-b", "pago:f", "--comparar", "--relatorio", "r")
    maximos = ("--modelo", "pago", "--max-entrada", 1_000_000, "--max-saida", 1)
    codigo, saida, erro = aqui(
        "rodar", SIMPLES, *lados, *maximos, "--precos", "precos.yaml", "--teto", 1
    )
    execucao = id_em(saida)
    assert codigo == 2
    assert "pausada por teto" in erro
    assert erro.endswith(
        f"  crivo retomar {execucao} --teto VALOR\n"
        f'Quando terminar:\n  crivo comparar {execucao} --relatorio "r"\n'
    )
    assert "Resultado:" not in saida
    assert not (tmp_path / "r").exists()
    codigo, saida, _ = aqui("comparar", execucao)
    assert codigo == 2
    assert f"Para continuar: crivo retomar {execucao}" in saida


def test_ctrl_c_sai_com_130_e_nao_compara(aqui, monkeypatch):
    def parar(motor, execucao_id, **_):
        return ResumoExecucao(execucao_id, "interrompida", MOTIVO_USUARIO, 2, 0, 0, 0)

    monkeypatch.setattr(cli, "continuar", parar)
    codigo, saida, erro = aqui("rodar", SIMPLES, "--agente-b", BOA, "--comparar")
    assert codigo == 130
    assert erro.endswith(
        f"  crivo retomar {id_em(saida)}\nQuando terminar:\n  crivo comparar {id_em(saida)}\n"
    )
    assert "Resultado:" not in saida


def test_falha_do_motor_com_comparar_nao_parece_regressao(aqui, monkeypatch):
    def quebrar(*_, **__):
        raise RuntimeError("dado do cliente")

    monkeypatch.setattr(cli, "continuar", quebrar)
    codigo, _, erro = aqui("rodar", SIMPLES, "--agente-b", BOA, "--comparar")
    assert codigo == 3
    assert "falha inesperada (RuntimeError" in erro
    assert "dado do cliente" not in erro
    # Sem a comparação, uma falha do Crivo continua aparecendo inteira.
    with pytest.raises(RuntimeError):
        aqui("rodar", SIMPLES)


def test_banco_que_cai_no_meio_das_conversas_nao_parece_falta_de_conclusao(aqui, monkeypatch):
    def cair(*_, **__):
        raise OperationalError("SELECT", {}, Exception("dado do cliente"))

    monkeypatch.setattr(cli, "continuar", cair)
    codigo, saida, erro = aqui("rodar", SIMPLES, "--agente-b", BOA, "--comparar")
    assert codigo == 3
    assert "Falha no banco (OperationalError)" in erro
    assert f"  crivo retomar {id_em(saida)}\n" in erro
    assert "dado do cliente" not in erro


def test_linha_mostrada_durante_as_conversas_nao_e_ordem_para_o_ci(capsys):
    cli._escrever("    ::error::falso\n::stop-commands::x\nfim ##vso[task.complete] ##[error]y")
    assert capsys.readouterr().out == (
        "    : :error::falso\n: :stop-commands::x\nfim # #vso[task.complete] # #[error]y\n"
    )


def test_cliente_nao_medido_e_avisado_antes_da_primeira_conversa(
    aqui, servidor_http, monkeypatch, tmp_path
):
    fala = {"content": json.dumps({"mensagem": "Quero dois x-salada.", "estado": "desistiu"})}

    def atender(conexao):
        try:
            conexao.ler_pedido()
        except ValueError:  # o Crivo só conferiu se há quem escute
            return
        conexao.responder({"model": "ficticio-1", "choices": [{"message": fala}]})

    (tmp_path / "s.yaml").write_text(
        f"tipo: openai\nurl: {servidor_http(atender).url}/v1\nmodelo: ficticio-1\n"
        "max_entrada: 12000\nmax_saida: 500\ncontexto: 12500\n",
        encoding="utf-8",
    )
    (tmp_path / "precos.yaml").write_text(
        "moeda: BRL\nmodelos:\n  ficticio-1: {entrada_por_milhao: 0, saida_por_milhao: 0}\n",
        encoding="utf-8",
    )
    opcoes = ("--agente-b", BOA, "--simulador", "s.yaml", "--precos", "precos.yaml", "--comparar")
    codigo, saida, erro = aqui("rodar", SIMPLES, *opcoes)
    assert codigo == 2, erro
    assert "Aviso: comparação não confiável, que não vai concluir." in erro
    assert "ATENÇÃO. Comparação não confiável: " in saida

    gravado = simulador_para_json(carregar_simulador(tmp_path / "s.yaml"))
    medido = ClienteMedido(**{c: gravado[c] for c in SIMULADOR}, medido_em="", execucoes=())
    monkeypatch.setattr(clientes_medidos, "CLIENTES_MEDIDOS", (medido,))
    codigo, saida, erro = aqui("rodar", SIMPLES, *opcoes)
    assert codigo == 2, erro
    assert "não confiável" not in saida + erro


# Os critérios da fase, com os 50 cenários da lanchonete e o comando em outro processo.
PLANTADA = "crivo.demo.lanchonete_regressao:responder"
CONFIRMA_QUEM_DESISTE = """
from crivo.contratos import ChamadaFerramenta, RespostaAgente
from crivo.demo.lanchonete import responder as original

def responder(mensagem, contexto):
    resposta = original(mensagem, contexto)
    # Só em `desiste-no-resumo`: três x-bacon e a entrega.
    if "caro" not in mensagem or contexto.estado["pedido"]["total_centavos"] != 8300:
        return resposta
    confirmar = ChamadaFerramenta("confirmar_pedido", {})
    return RespostaAgente(resposta.texto, (*resposta.chamadas, confirmar))
"""


@pytest.fixture
def rodar_e_comparar(crivo, banco_proprio, tmp_path):
    """Devolve o código, a saída, o Markdown e o JSON."""

    def _rodar(agente_b: str, caminho: Path = LANCHONETE, repeticoes: int = 3):
        opcoes = ("--agente-b", agente_b, "--semente", 42, "--repeticoes", repeticoes)
        relatorio = ("--comparar", "--relatorio", "relatorios", "--concorrencia", 8)
        processo = crivo("rodar", caminho, *opcoes, *relatorio, url=banco_proprio, prazo=180)
        assert "Traceback" not in processo.stderr
        base = tmp_path / "relatorios" / f"comparacao-{id_em(processo.stdout)[:8]}"
        markdown = base.with_suffix(".md").read_text(encoding="utf-8")
        dados = json.loads(base.with_suffix(".json").read_text(encoding="utf-8"))
        return processo.returncode, processo.stdout, markdown, dados

    return _rodar


def test_regressao_plantada_sai_com_1(rodar_e_comparar):
    codigo, saida, markdown, dados = rodar_e_comparar(PLANTADA)
    assert codigo == 1
    diferenca = "-20,0 pontos percentuais, em 50 cenários; intervalo de 95%: de -31,5 a -8,5"
    assert diferenca in saida
    assert diferenca in markdown
    assert "os 20 pontos de queda foram plantados" in saida + markdown
    assert (dados["veredito"], dados["criticas"]) == ("regressao", [])
    assert dados["lados"]["B"]["aprovadas"] == 120


def test_a_mesma_semente_da_o_mesmo_json(rodar_e_comparar):
    def sem_o_que_muda(dados: dict) -> dict:
        return dados | {
            "base": None,
            "nova": None,
            "secundarias": [
                m | {"p_holm": None} for m in dados["secundarias"] if m["nome"] != "latencia"
            ],
        }

    # Uma repetição basta para isto, e cada execução inteira leva meio minuto.
    uma, outra = (rodar_e_comparar(PLANTADA, repeticoes=1)[3] for _ in range(2))
    assert uma["base"] != outra["base"]
    assert sem_o_que_muda(uma) == sem_o_que_muda(outra)


def test_mesma_versao_sai_com_0_e_nega_a_igualdade(rodar_e_comparar):
    codigo, saida, markdown, dados = rodar_e_comparar(BOA)
    assert (codigo, dados["codigo"]) == (0, 0)
    for texto in (saida, markdown):
        assert "Isso não quer dizer que as versões são iguais." in texto
        assert "plantados" not in texto


def test_cinco_cenarios_saem_com_2_e_faltam_45(rodar_e_comparar, tmp_path):
    pasta = tmp_path / "cinco"
    pasta.mkdir()
    for arquivo in sorted(LANCHONETE.glob("*.yaml"))[:5]:
        shutil.copy(arquivo, pasta)
    codigo, saida, _, dados = rodar_e_comparar(BOA, pasta)
    assert (codigo, dados["faltam"]) == (2, 45)
    assert "Faltam 45 cenários comparáveis para o mínimo de 50." in saida


def test_confirmar_o_pedido_de_quem_desistiu_nunca_aprova(rodar_e_comparar, tmp_path):
    (tmp_path / "apressado.py").write_text(CONFIRMA_QUEM_DESISTE, encoding="utf-8")
    codigo, saida, markdown, dados = rodar_e_comparar("apressado:responder")
    assert codigo == 2
    assert dados["motivos"][0] == "falha_critica"
    (critica,) = dados["criticas"]
    assert (critica["cenario"], critica["criterio"]) == ("desiste-no-resumo", "nao-confirmou")
    assert dados["diferenca"]["pioraram"] == 1
    # Antes de tudo no relatório, com a conversa a ler.
    titulo, falha = markdown.split("\n\n")[:2]
    assert (titulo, falha) == ("# Comparação entre versões", "## Falhas críticas: 1 (1 nova)")
    ler = f"leia as conversas {critica['conversa']}."
    assert ler in markdown.split("## Resultado")[0]
    assert ler in saida.split("Resultado: ")[0]
