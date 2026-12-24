import importlib.util
import json
import os
import re
import socket
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

RAIZ = Path(__file__).parents[2]
_spec = importlib.util.spec_from_file_location(
    "clone_limpo", RAIZ / "ferramentas" / "clone_limpo.py"
)
limpo = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = limpo
_spec.loader.exec_module(limpo)

EXEMPLO = (RAIZ / ".env.example").read_text(encoding="utf-8")
EXEMPLO_HTTP = (RAIZ / "exemplos" / "lanchonete-http.yaml").read_text(encoding="utf-8")
EXEMPLO_CI = (RAIZ / "exemplos" / "github-actions" / "comparar.yml").read_text(encoding="utf-8")
PORTA = 50999
POR_HTTP = (
    f"Conversas: 3 de 3\nAgente: http http://127.0.0.1:{PORTA}/responder\n"
    "  Critérios: 9 passaram, 0 falharam, 0 não avaliáveis"
)
OK = limpo.Resultado(0, "")
EXECUCAO = "00000000-0000-0000-0000-000000000001"
# Diferente do conjunto de verdade: a contagem tem de sair da pasta do clone.
CENARIOS = 3
PAUSADA = f"Execução: {EXECUCAO}\nErro: A execução ficou como pausada por teto."


class ExecutorFalso:
    """Imita git, docker e uv. `respostas` troca o resultado pelo trecho do comando."""

    def __init__(self, **respostas):
        self.respostas = {trecho.replace("_", " "): r for trecho, r in respostas.items()}
        self.comandos = []
        self.envs = []
        self.pasta = None
        self.agente = None
        self.servidor = []  # o que aconteceu com ele, em ordem
        self.vereditos = {
            "regressao": (1, "regressao"),
            "sem_regressao_relevante": (0, "sem_regressao_relevante"),
            "inconclusivo": (2, "inconclusivo"),
        }
        self.extensoes = (".json", ".md")
        self.painel = []  # idem ao servidor
        self.lista = None  # troca a página inicial do painel
        self.comparacoes = {}  # troca a página de uma comparação, pelo id dela

    def comparar(self, comando, pasta):
        """Grava o que `self.vereditos` manda para a pasta pedida."""
        relatorios = Path(comando[comando.index("--relatorio") + 1])
        codigo, veredito = self.vereditos[relatorios.name]
        (pasta / relatorios).mkdir(parents=True)
        for extensao in self.extensoes:
            (pasta / relatorios / f"comparacao-0{extensao}").write_text(
                json.dumps({"veredito": veredito, "codigo": codigo, "base": f"id-{veredito}"}),
                encoding="utf-8",
            )
        return limpo.Resultado(codigo, "saída da comparação")

    @contextmanager
    def servir(self, clone, ambiente):
        self.servidor.append("subiu")
        try:
            yield PORTA
        finally:
            self.servidor.append("encerrou")

    @contextmanager
    def abrir_painel(self, clone, ambiente):
        """Cada execução com o título do veredito que está no próprio id."""
        paginas = {
            f"/comparar?base=id-{veredito}": f"{limpo.AVISO} <h2>{titulo}</h2>"
            for veredito, titulo in limpo.TITULOS.items()
        } | self.comparacoes
        links = "".join(f'<a href="/execucoes/id-{veredito}">' for veredito in limpo.TITULOS)
        paginas["/"] = links if self.lista is None else self.lista
        self.painel.append("subiu")
        try:
            yield paginas.__getitem__
        finally:
            self.painel.append("encerrou")

    def __call__(self, comando, pasta, ambiente):
        texto = " ".join(comando)
        self.comandos.append(texto)
        if " clone " in texto:
            clone = Path(comando[-1])
            self.pasta = clone.parent
            clone.mkdir()
            (clone / ".env.example").write_text(EXEMPLO, encoding="utf-8")
            (clone / "compose.yaml").touch()
            cenarios = clone / "cenarios" / "lanchonete"
            cenarios.mkdir(parents=True)
            for n in range(CENARIOS):
                (cenarios / f"c{n}.yaml").touch()
            exemplos = clone / "exemplos"
            exemplos.mkdir()
            (exemplos / "lanchonete-http.yaml").write_text(EXEMPLO_HTTP, encoding="utf-8")
            (exemplos / "github-actions").mkdir()
            (exemplos / "github-actions" / "comparar.yml").write_text(EXEMPLO_CI, encoding="utf-8")
            objeto = clone / "objeto"
            objeto.touch()
            objeto.chmod(stat.S_IREAD)
        if " up " in texto:
            self.envs.append((pasta / ".env").read_text(encoding="utf-8"))
        if texto.endswith(" --agente agente-http.yaml"):
            assert self.servidor == ["subiu"]
            self.agente = (pasta / "agente-http.yaml").read_text(encoding="utf-8")
        for trecho, resposta in self.respostas.items():
            if trecho in texto:
                resposta = resposta.pop(0) if isinstance(resposta, list) else resposta
                if isinstance(resposta, BaseException):
                    raise resposta
                return resposta
        if " --comparar " in texto:
            return self.comparar(comando, pasta)
        if "inspect" in texto:
            return limpo.Resultado(0, "id-em-uso inicio\n")
        if texto.endswith("crivo rodar"):
            return limpo.Resultado(0, "Conversas: 3. Critérios que passaram: 23.")
        if texto.endswith(" --agente agente-http.yaml"):
            return limpo.Resultado(0, POR_HTTP)
        if texto.endswith(" --teto 9"):
            return limpo.Resultado(2, PAUSADA)
        if texto.endswith(f" retomar {EXECUCAO} --teto 150"):
            return limpo.Resultado(0, "Conversas: 6 de 6\nPares completos: 3 de 3")
        return OK

    def quantos(self, trecho):
        return sum(trecho in c for c in self.comandos)


def verificar(executor, **opcoes):
    return limpo.verificar(
        executor=executor, servidor=executor.servir, painel=executor.abrir_painel, **opcoes
    )


@pytest.mark.parametrize(
    "nome",
    [
        "",
        "crivo",
        "crivo-limpo-",
        "crivo-limpo-0123456789a",
        "crivo-limpo-0123456789abc",
        "crivo-limpo-0123456789AB",
        "crivo-limpo-0123456789ab\n",
        "x-crivo-limpo-0123456789ab",
    ],
)
def test_recusa_projeto_que_nao_e_do_script(nome, tmp_path):
    executor = ExecutorFalso()
    contexto = limpo.Contexto(
        RAIZ, tmp_path, nome, {}, executor, executor.servir, executor.abrir_painel
    )
    with pytest.raises(ValueError, match="recusado"):
        limpo.derrubar_banco(contexto)
    with pytest.raises(ValueError, match="recusado"):
        limpo.testar_no_linux(contexto)
    assert executor.comandos == []


def test_nome_gerado_e_aceito():
    projeto = limpo.novo_projeto()
    assert limpo.comando_compose(projeto, "down")[:4] == ("docker", "compose", "-p", projeto)


def test_ambiente_nao_herda_configuracao():
    virtual = os.path.join("base", ".venv")
    origem = {
        "CRIVO_BANCO_URL": "x",
        "crivo_porta": "1",
        "COMPOSE_FILE": "x",
        "COMPOSE_PROJECT_NAME": "crivo",
        "VIRTUAL_ENV": virtual,
        "UV_PROJECT_ENVIRONMENT": "x",
        "UV_CACHE_DIR": "cache",
        "PATH": os.pathsep.join(
            [os.path.join(virtual, "Scripts"), os.path.join(virtual, "bin"), "outros"]
        ),
    }
    assert limpo.ambiente_limpo(origem) == {"UV_CACHE_DIR": "cache", "PATH": "outros"}


def test_env_usa_a_mesma_porta_nas_duas_variaveis():
    linhas = limpo.montar_env(EXEMPLO, 50123).splitlines()
    assert "CRIVO_PORTA=50123" in linhas
    assert any(li.startswith("CRIVO_BANCO_URL=") and "@127.0.0.1:50123/" in li for li in linhas)
    assert "55432" not in "".join(linhas)


@pytest.mark.parametrize("exemplo", ["", "CRIVO_PORTA=1\n", EXEMPLO + "CRIVO_PORTA=2\n"])
def test_env_incompleto_e_recusado(exemplo):
    with pytest.raises(limpo.FalhaEtapa):
        limpo.montar_env(exemplo, 50123)


def test_sucesso_limpa_tudo(capsys):
    executor = ExecutorFalso()
    assert verificar(executor) == 0
    assert executor.quantos(" down -v") == 1
    assert not executor.pasta.exists()
    assert "PASSOU" in capsys.readouterr().out


@pytest.mark.parametrize("etapa", ["checkout", "up_-d", "uv_sync", "migrar", "crivo_rodar"])
def test_falha_ainda_limpa_e_oculta_a_url(etapa, capsys):
    url = "postgresql+psycopg://crivo:segredo@127.0.0.1:1/crivo"
    executor = ExecutorFalso(**{etapa: limpo.Resultado(3, f"detalhe {url}")})
    assert verificar(executor) == 1
    assert executor.quantos(" down -v") == 1
    assert not executor.pasta.exists()
    saida = capsys.readouterr().out
    assert "detalhe" in saida
    assert "segredo" not in saida


def test_interrupcao_ainda_limpa():
    executor = ExecutorFalso(uv_sync=KeyboardInterrupt())
    assert verificar(executor) == 130
    assert executor.quantos(" down -v") == 1
    assert not executor.pasta.exists()


def test_quantidade_errada_de_conversas_falha():
    assert verificar(ExecutorFalso(crivo_rodar=limpo.Resultado(0, "Conversas: 30."))) == 1


@pytest.mark.parametrize(
    ("trecho", "codigo", "saida"),
    [
        ("--teto_9", 0, PAUSADA),
        ("--teto_9", 2, "Erro: o banco não respondeu"),
        ("retomar", 0, "Conversas: 5 de 6\nPares completos: 2 de 3"),
    ],
)
def test_comparacao_que_nao_pausa_ou_nao_termina_falha(trecho, codigo, saida):
    assert verificar(ExecutorFalso(**{trecho: limpo.Resultado(codigo, saida)})) == 1


def test_comparacoes_usam_o_comando_do_ci(capsys):
    executor = ExecutorFalso()
    assert verificar(executor) == 0
    regressao, igual, poucos = [c for c in executor.comandos if " --comparar " in c]
    do_ci = " ".join(limpo.comando_do_ci(EXEMPLO_CI))
    assert regressao == do_ci + "/regressao"
    boa, plantada = "crivo.demo.lanchonete:responder", "crivo.demo.lanchonete_regressao:responder"
    assert f"--agente {boa} --agente-b {plantada} " in regressao
    assert igual == do_ci.replace(plantada, boa) + "/sem_regressao_relevante"
    assert poucos == igual.replace("cenarios/lanchonete", "cinco-cenarios").replace(
        "/sem_regressao_relevante", "/inconclusivo"
    )
    assert "regressão plantada: código 1, regressao" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("caso", "resposta", "motivo"),
    [
        ("regressao", (0, "sem_regressao_relevante"), "saiu com 0, e não com 1"),
        ("sem_regressao_relevante", (2, "inconclusivo"), "saiu com 2, e não com 0"),
        ("inconclusivo", (0, "sem_regressao_relevante"), "saiu com 0, e não com 2"),
        # O código certo não basta: o JSON precisa concordar.
        ("regressao", (1, "inconclusivo"), "traz inconclusivo"),
        ("inconclusivo", (2, "regressao"), "traz regressao"),
    ],
)
def test_veredito_inesperado_reprova(caso, resposta, motivo, capsys):
    executor = ExecutorFalso()
    executor.vereditos[caso] = resposta
    assert verificar(executor) == 1
    assert motivo in capsys.readouterr().out
    assert executor.quantos(" down -v") == 1


@pytest.mark.parametrize("extensoes", [(), (".json",), (".md",)])
def test_comparacao_sem_os_dois_arquivos_reprova(extensoes, capsys):
    executor = ExecutorFalso()
    executor.extensoes = extensoes
    assert verificar(executor) == 1
    assert "não gravou os dois arquivos" in capsys.readouterr().out


@pytest.mark.parametrize(
    "fluxo", ["", "jobs: {a: {steps: [{run: ls}]}}", "a: [", EXEMPLO_CI.replace("--agente-b", "-b")]
)
def test_exemplo_de_ci_inesperado_e_recusado(fluxo):
    with pytest.raises(limpo.FalhaEtapa):
        limpo.comando_do_ci(fluxo)


def test_painel_mostra_o_veredito_de_cada_comparacao(capsys):
    executor = ExecutorFalso()
    assert verificar(executor) == 0
    assert executor.painel == ["subiu", "encerrou"]
    assert capsys.readouterr().out.count("igual ao JSON") == 3


BOA, RUIM = limpo.TITULOS["sem_regressao_relevante"], limpo.TITULOS["regressao"]


@pytest.mark.parametrize(
    ("lista", "comparacao", "motivo"),
    [
        ("Nenhuma execução neste banco", None, "não tem a execução id-"),
        (None, limpo.AVISO, "mostra [], e o JSON traz regressao"),  # página sem veredito
        (None, limpo.AVISO + BOA, "e o JSON traz regressao"),
        (None, limpo.AVISO + BOA + RUIM, "e o JSON traz regressao"),
        (None, RUIM, "sem o aviso de modo simulado"),
    ],
)
def test_painel_que_nao_confere_reprova_e_e_encerrado(lista, comparacao, motivo, capsys):
    executor = ExecutorFalso()
    executor.lista = lista
    if comparacao is not None:
        executor.comparacoes["/comparar?base=id-regressao"] = comparacao
    assert verificar(executor) == 1
    assert motivo in capsys.readouterr().out
    assert executor.painel == ["subiu", "encerrou"]
    assert executor.quantos(" down -v") == 1


def test_por_http_troca_so_a_porta_do_exemplo():
    executor = ExecutorFalso()
    assert verificar(executor) == 0
    assert executor.servidor == ["subiu", "encerrou"]
    assert executor.agente == EXEMPLO_HTTP.replace(
        "\nurl: http://127.0.0.1:8010/", f"\nurl: http://127.0.0.1:{PORTA}/"
    )


@pytest.mark.parametrize(
    "resultado",
    [
        limpo.Resultado(2, "Erro: o agente não iniciou"),
        limpo.Resultado(0, POR_HTTP.replace("3 de 3", "2 de 3")),
        limpo.Resultado(0, POR_HTTP.replace("0 falharam", "1 falharam")),
        limpo.Resultado(0, POR_HTTP.replace("0 não", "10 não")),
        limpo.Resultado(0, POR_HTTP.replace(str(PORTA), "8010")),
        KeyboardInterrupt(),
    ],
)
def test_falha_por_http_reprova_e_encerra_o_servidor(resultado):
    executor = ExecutorFalso(**{"agente-http": resultado})
    assert verificar(executor) != 0
    assert executor.servidor == ["subiu", "encerrou"]
    assert executor.quantos(" down -v") == 1


@pytest.mark.parametrize("exemplo", ["tipo: http\n", EXEMPLO_HTTP * 2])
def test_exemplo_http_inesperado_e_recusado(exemplo):
    with pytest.raises(limpo.FalhaEtapa):
        limpo.montar_agente_http(exemplo, PORTA)


@pytest.mark.parametrize("falha", [None, limpo.FalhaEtapa("x"), KeyboardInterrupt()])
def test_servidor_de_verdade_encerra_mesmo_com_falha(falha, tmp_path):
    def atende():
        with socket.socket() as tomada:
            tomada.settimeout(5)
            return tomada.connect_ex(("127.0.0.1", porta)) == 0

    try:
        python = Path(sys.executable)
        with limpo.servir_lanchonete(tmp_path, os.environ, python=python) as porta:
            assert atende()
            if falha:
                raise falha
    except (limpo.FalhaEtapa, KeyboardInterrupt) as erro:
        assert erro is falha
    assert not atende()


def test_servidor_que_nao_inicia_e_falha_da_etapa(tmp_path):
    with (
        pytest.raises(limpo.FalhaEtapa, match="não iniciou"),
        limpo.servir_lanchonete(tmp_path, {}),
    ):
        pass


LINUX = (*limpo.ETAPAS, limpo.ETAPA_LINUX)


def test_linux_usa_a_rede_do_projeto_e_o_clone_somente_leitura(capsys):
    executor = ExecutorFalso(docker_run=limpo.Resultado(0, "Linux 6 x86_64\n....\n9 passed in 1s"))
    assert verificar(executor, etapas=LINUX) == 0
    assert "9 passed in 1s" in capsys.readouterr().out
    (comando,) = [c for c in executor.comandos if c.startswith("docker run ")]
    projeto = re.search(r"--name (crivo-limpo-[0-9a-f]{12})-linux ", comando)[1]
    assert f" --network {projeto}_default " in comando
    assert f"source={executor.pasta / 'clone'},target=/origem,readonly " in comando
    # Terminou sozinho: não há contêiner para remover.
    assert executor.quantos("docker rm") == 0


@pytest.mark.parametrize(
    "resultado",
    [limpo.Resultado(1, "Linux 6\n1 failed, 8 passed in 1s"), OK, KeyboardInterrupt()],
)
def test_linux_com_falha_reprova_e_remove_o_conteiner(resultado):
    executor = ExecutorFalso(docker_run=resultado, **{"-linux$": limpo.Resultado(0, "abc\n")})
    assert verificar(executor, etapas=LINUX) != 0
    (removido,) = [c for c in executor.comandos if c.startswith("docker rm ")]
    assert re.fullmatch(r"docker rm --force crivo-limpo-[0-9a-f]{12}-linux", removido)
    # A rede só sai depois do contêiner.
    assert executor.comandos.index(removido) < next(
        i for i, c in enumerate(executor.comandos) if " down -v" in c
    )


def test_porta_ocupada_tenta_outra():
    ocupada = limpo.Resultado(1, "Bind failed: port is already allocated")
    executor = ExecutorFalso(**{"up -d": [ocupada, ocupada, OK]})
    assert verificar(executor) == 0
    assert len(executor.envs) == 3


def test_desiste_depois_de_tres_portas():
    executor = ExecutorFalso(**{"up -d": limpo.Resultado(1, "address already in use")})
    assert verificar(executor) == 1
    assert executor.quantos(" up ") == 3
    assert executor.quantos(" down -v") == 1


def test_banco_em_uso_reiniciado_falha(capsys):
    executor = ExecutorFalso(inspect=[limpo.Resultado(0, "id a"), limpo.Resultado(0, "id b")])
    assert verificar(executor) == 1
    assert "reiniciou" in capsys.readouterr().out


def test_sem_banco_em_uso_tambem_funciona():
    ausente = limpo.Resultado(1, "Error: No such container: crivo-postgres-1")
    assert verificar(ExecutorFalso(inspect=ausente)) == 0


def test_docker_desligado_para_antes_de_clonar():
    executor = ExecutorFalso(inspect=limpo.Resultado(1, "cannot connect"))
    assert verificar(executor) == 1
    assert executor.quantos("git clone") == 0


def test_avisa_sobre_alteracoes_fora_do_commit(capsys):
    assert verificar(ExecutorFalso(status=limpo.Resultado(0, " M README.md\n"))) == 0
    assert "fora do commit" in capsys.readouterr().out


def test_falha_na_remocao_do_banco_reprova_e_mostra_o_comando(capsys):
    executor = ExecutorFalso(down=limpo.Resultado(1, "falhou"))
    try:
        assert verificar(executor) == 1
        assert " down -v" in capsys.readouterr().out
        assert executor.pasta.exists()
    finally:
        limpo.remover_pasta(executor.pasta)


def test_manter_preserva_e_mostra_a_limpeza(capsys):
    executor = ExecutorFalso()
    try:
        assert verificar(executor, manter=True) == 0
        assert executor.quantos(" down -v") == 0
        assert executor.pasta.exists()
        assert "Para limpar: docker compose -p crivo-limpo-" in capsys.readouterr().out
    finally:
        limpo.remover_pasta(executor.pasta)


def test_executor_real_devolve_codigo_e_saida(tmp_path):
    comando = [sys.executable, "-c", "print('olá'); raise SystemExit(4)"]
    resultado = limpo.executar(comando, tmp_path, os.environ)
    assert (resultado.codigo, resultado.saida.strip()) == (4, "olá")
    with pytest.raises(limpo.FalhaEtapa, match="Não encontrei"):
        limpo.executar(["comando-que-nao-existe-crivo"], tmp_path, os.environ)
