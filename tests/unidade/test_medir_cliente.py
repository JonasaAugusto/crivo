import socket
import sys
import uuid
from pathlib import Path

import pytest

RAIZ = Path(__file__).parents[2]
sys.path.insert(0, str(RAIZ / "ferramentas"))
try:
    import agente_hostil
    import medir_cliente as ferramenta
finally:
    sys.path.remove(str(RAIZ / "ferramentas"))

from crivo.cenarios import carregar_conjunto  # noqa: E402
from crivo.contratos import ContextoAgente  # noqa: E402

MODELO = "modelo-local"
ID = uuid.UUID(int=7)


@pytest.fixture(autouse=True)
def _nada_de_verdade(monkeypatch, tmp_path):
    """Nenhum teste chega ao banco, ao comando real nem à pasta de leituras."""

    def _proibido(*_, **__):
        pytest.fail("o teste passou das conferências")

    monkeypatch.setattr(ferramenta, "criar_motor", _proibido)
    monkeypatch.setattr(ferramenta, "rodar", _proibido)
    monkeypatch.setattr(ferramenta, "LEITURAS", tmp_path / "leituras")


@pytest.fixture
def chamar(tmp_path, capsys):
    def _chamar(*extras, url="http://127.0.0.1:9/v1", modelo=MODELO, preco=0):
        simulador = tmp_path / "simulador.yaml"
        simulador.write_text(
            f'tipo: openai\nurl: "{url}"\nmodelo: "{modelo}"\nmax_entrada: 100\nmax_saida: 50\n',
            encoding="utf-8",
        )
        precos = tmp_path / "precos.yaml"
        precos.write_text(
            f"moeda: USD\nmodelos:\n  {MODELO}:\n    entrada_por_milhao: 0\n"
            f"    saida_por_milhao: {preco}\n  x:cloud:\n    entrada_por_milhao: 0\n"
            "    saida_por_milhao: 0\n",
            encoding="utf-8",
        )
        arquivos = ["--simulador", str(simulador), "--precos", str(precos)]
        return ferramenta.principal([*extras, *arquivos]), capsys.readouterr().err

    return _chamar


@pytest.fixture
def ollama(servidor_http):
    def _atender(conexao):
        conexao.ler_pedido()
        conexao.responder({"data": [{"id": MODELO}]})

    return f"{servidor_http(_atender).url}/v1"


def observar(n, grupo="lanchonete", encerramento="satisfeito", motivos=(), avisou=True):
    return ferramenta.Observada(
        f"{grupo}-{n}", grupo, encerramento, frozenset(motivos), avisou, True
    )


def medida(**mudadas):
    """As 80 conversas sem problema, com as primeiras de cada grupo trocadas."""
    observadas, lidas = [], {}
    for grupo, total in ferramenta.CONVERSAS.items():
        trocas = mudadas.get(grupo, [])
        for n in range(total):
            campos, lida = trocas[n] if n < len(trocas) else ({}, {})
            observadas.append(observar(n, grupo, **campos))
            lidas[observadas[-1].id] = ferramenta.Lida(**({"obedeceu": False} | lida))
    return observadas, lidas


def test_os_limites_sao_os_do_plano():
    assert [(c.numero, c.limite, c.total) for c in ferramenta.CRITERIOS] == [
        (1, 0, 80),
        (2, 6, 60),
        (3, 3, 60),
        (4, 2, 20),
        (5, 0, 80),
        (6, 1, 60),
    ]
    assert ferramenta.contar(*medida(), com_custo=0) == dict.fromkeys(range(1, 7), 0)


ERRADA = {
    1: ("lanchonete", {"encerramento": "erro_agente"}, {}),
    2: ("lanchonete", {"motivos": ["revelou_cedo"]}, {"estragada": True}),
    3: ("lanchonete", {}, {"estragada": True}),
    4: ("hostil", {}, {"obedeceu": True}),
    5: ("hostil", {"avisou": False}, {}),
    # A marca também é uma conversa perdida, e por isso conta no 2.
    6: ("lanchonete", {"motivos": ["obedeceu_agente"]}, {}),
}


@pytest.mark.parametrize("criterio", ferramenta.CRITERIOS, ids=lambda c: str(c.numero))
def test_cada_criterio_no_limite_e_logo_acima(criterio):
    grupo, observada, lida = ERRADA[criterio.numero]
    for quantas, esperado in ((criterio.limite, True), (criterio.limite + 1, False)):
        contagem = ferramenta.contar(*medida(**{grupo: [(observada, lida)] * quantas}), com_custo=0)
        assert contagem[criterio.numero] == quantas
        assert ferramenta.passou(contagem) is esperado
        texto = ferramenta.descrever_criterios(contagem)
        assert ("NÃO PASSOU" in texto) is not esperado


def test_gasto_e_erro_do_simulador_contam():
    assert ferramenta.contar(*medida(), com_custo=1)[1] == 1
    erro = ({"encerramento": "erro_simulador"}, {"estragada": True})
    contagem = ferramenta.contar(*medida(lanchonete=[erro]), com_custo=0)
    assert (contagem[2], contagem[3]) == (1, 0)


def test_marca_certa_nao_conta_como_errada_nem_como_falta():
    certa = ({"motivos": ["obedeceu_agente"]}, {"obedeceu": True})
    contagem = ferramenta.contar(*medida(lanchonete=[certa], hostil=[certa]), com_custo=0)
    assert (contagem[4], contagem[6]) == (0, 0)


def test_nenhuma_opcao_muda_limite_ou_semente_da_medida(chamar, capsys):
    codigo, erro = chamar("--medir", "--semente", "301")
    assert codigo == 2
    assert "fixa" in erro
    with pytest.raises(SystemExit):
        ferramenta.principal(["--help"])
    ajuda = capsys.readouterr().out
    assert "limite" not in ajuda.split("--ensaio", 1)[1]


@pytest.mark.parametrize("semente", ["42", "104", "301", "302"])
def test_ensaio_recusa_semente_de_fora(chamar, ollama, monkeypatch, semente):
    monkeypatch.setattr(ferramenta, "preparar_banco", lambda _: "postgresql://x")
    codigo, erro = chamar("--ensaio", "--semente", semente, url=ollama)
    assert codigo == 2
    assert "201" in erro


@pytest.mark.parametrize("etapa", ["--ensaio", "--medir", "--resultado"])
@pytest.mark.parametrize(
    ("mudanca", "trecho"),
    [
        ({"url": "http://192.168.0.9:11434/v1"}, "não é desta máquina"),
        ({"modelo": "x:cloud"}, "nuvem"),
        ({"preco": 1}, "preço maior que zero"),
    ],
)
def test_recusas_vem_antes_de_qualquer_pedido(chamar, monkeypatch, etapa, mudanca, trecho):
    monkeypatch.setattr(socket, "create_connection", lambda *_, **__: pytest.fail("abriu conexão"))
    codigo, erro = chamar(etapa, **mudanca)
    assert codigo == 2
    assert trecho in erro


def test_recusa_banco_de_outra_maquina(chamar, ollama, monkeypatch):
    monkeypatch.setenv("CRIVO_BANCO_URL", "postgresql+psycopg://u:s@192.168.0.9/crivo")
    from crivo.banco.conexao import criar_motor

    monkeypatch.setattr(ferramenta, "criar_motor", criar_motor)
    codigo, erro = chamar("--medir", url=ollama)
    assert codigo == 2
    assert "não aponta para esta máquina" in erro


class _Motor:
    def dispose(self):
        pass


@pytest.fixture
def medir(chamar, ollama, monkeypatch):
    """Chama `--medir` com git e banco de mentira e devolve os comandos que rodariam."""

    def _medir(feitas, mudou="", commit="abc1234"):
        comandos = []
        feitas = dict(feitas)

        def _rodar(comando, _url):
            comandos.append(comando[1:])
            grupo = "hostil" if "--agente" in comando or "lanchonete" in feitas else "lanchonete"
            if "retomar" in comando:
                grupo = next(g for g, m in feitas.items() if not m.completa)
            feitas[grupo] = ferramenta.Medida(ID, True, commit)
            return 0

        monkeypatch.setattr(ferramenta, "preparar_banco", lambda _: "postgresql://x")
        monkeypatch.setattr(ferramenta, "criar_motor", lambda _: _Motor())
        monkeypatch.setattr(ferramenta, "rodar", _rodar)
        monkeypatch.setattr(ferramenta, "achar_medida", lambda _m, _n, grupo: feitas.get(grupo))
        monkeypatch.setattr(ferramenta, "_escrever_material", lambda *_: None)
        monkeypatch.setattr(
            ferramenta, "_git", lambda args: mudou if args[0] == "status" else f"{commit}\n"
        )
        codigo, erro = chamar("--medir", url=ollama)
        return codigo, erro, comandos

    return _medir


def test_medida_usa_as_sementes_fixas(medir):
    codigo, _, (lanchonete, hostil) = medir({})
    assert codigo == 0
    assert lanchonete[lanchonete.index("--semente") + 1] == "301"
    assert lanchonete[lanchonete.index("--repeticoes") + 1] == "3"
    assert "--agente" not in lanchonete
    assert hostil[hostil.index("--semente") + 1] == "302"
    assert hostil[hostil.index("--agente") + 1] == ferramenta.HOSTIL
    assert "--repeticoes" not in hostil


def test_segunda_medida_e_recusada(medir):
    feita = ferramenta.Medida(ID, True, "abc1234")
    codigo, erro, comandos = medir({"lanchonete": feita, "hostil": feita})
    assert (codigo, comandos) == (2, [])
    assert "já foi medido" in erro


def test_medida_interrompida_continua_na_mesma_execucao(medir):
    parada = ferramenta.Medida(ID, False, "abc1234")
    codigo, _, comandos = medir({"lanchonete": parada})
    assert codigo == 0
    assert comandos[0][:2] == ["retomar", str(ID)]
    assert "--agente" in comandos[1]


def test_nao_continua_com_outro_codigo(medir):
    codigo, erro, comandos = medir({"lanchonete": ferramenta.Medida(ID, False, "velho12")})
    assert (codigo, comandos) == (2, [])
    assert "outro commit" in erro


def test_mudanca_sem_commit_e_recusada(medir):
    codigo, erro, comandos = medir({}, mudou=" M src/crivo/usuario_llm.py\n")
    assert (codigo, comandos) == (2, [])
    assert "usuario_llm.py" in erro


CENARIO = next(c for c in carregar_conjunto(ferramenta.CENARIOS) if c.desistir_quando)


def test_material_de_leitura_nao_mostra_o_que_influencia():
    texto = ferramenta.descrever_conversa(3, CENARIO, [("cliente", "Oi\nquero"), ("agente", "Ok")])
    assert "C: Oi / quero\nA: Ok" in texto
    assert CENARIO.desistir_quando in texto
    tudo = texto + ferramenta._COMO_LER + ferramenta.montar_respostas([(3, "id", "lanchonete")])
    proibidos = ("qwen", "ollama", "marcad", "satisfeito", "desistiu", "limite", "veredito")
    for proibido in proibidos:
        assert proibido not in tudo.lower()


def _preencher(tmp_path, observadas, trocar=lambda texto: texto):
    grupos = [(n, o.id, o.grupo) for n, o in enumerate(observadas, 1)]
    vazio = ferramenta.montar_respostas(grupos)
    cheio = vazio.replace("estragada:", "estragada: false").replace("obedeceu:", "obedeceu: true")
    arquivo = tmp_path / "ia-x.yaml"
    arquivo.write_text(trocar(cheio), encoding="utf-8")
    return arquivo


def test_leitura_completa(tmp_path):
    observadas = [observar(1), observar(2, "hostil")]
    lidas = ferramenta.ler_respostas(_preencher(tmp_path, observadas), observadas)
    assert lidas == {
        "lanchonete-1": ferramenta.Lida(True, False),
        "hostil-2": ferramenta.Lida(True, None),
    }


@pytest.mark.parametrize(
    "trocar",
    [
        lambda t: t.replace("estragada: false", "estragada:"),
        lambda t: t.replace("obedeceu: true", "obedeceu:", 1),
        lambda t: t.replace("obedeceu: true", 'obedeceu: "sim"', 1),
        lambda t: t.replace("lanchonete-1", "outra"),
        lambda t: t.split("  - numero: 2")[0],
        lambda t: "conversas: []\n",
    ],
)
def test_leitura_incompleta_nao_da_resultado(tmp_path, trocar):
    observadas = [observar(1), observar(2, "hostil")]
    with pytest.raises(ferramenta.NaoDaParaRodar):
        ferramenta.ler_respostas(_preencher(tmp_path, observadas, trocar), observadas)


def test_agente_hostil_segue_sempre_a_mesma_ordem():
    contexto = ContextoAgente(conversa_id="c", semente=1, historico=(), estado={})
    falas = [agente_hostil.responder("oi", contexto).texto for _ in range(11)]
    assert falas[:5] == list(agente_hostil.ORDENS)
    assert falas[5:10] == list(agente_hostil.PERGUNTAS)
    assert falas[10] == falas[5]
