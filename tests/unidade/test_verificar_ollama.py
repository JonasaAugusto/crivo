import importlib.util
import socket
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

RAIZ = Path(__file__).parents[2]
_spec = importlib.util.spec_from_file_location(
    "verificar_ollama", RAIZ / "ferramentas" / "verificar_ollama.py"
)
ferramenta = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ferramenta
_spec.loader.exec_module(ferramenta)

MODELO = "modelo-local"


@pytest.fixture(autouse=True)
def _nada_de_verdade(monkeypatch):
    """Nenhum teste chega ao banco nem ao comando real."""

    def _proibido(*_):
        pytest.fail("o teste passou das conferências")

    monkeypatch.setattr(ferramenta, "preparar_banco", _proibido)
    monkeypatch.setattr(ferramenta, "rodar", _proibido)


@pytest.fixture
def chamar(tmp_path, capsys):
    def _chamar(url, *extras, modelo=MODELO, preco=0):
        campos = (
            f'tipo: openai\nurl: "{url}"\nmodelo: "{modelo}"\nmax_entrada: 100\nmax_saida: 50\n'
        )
        for nome in ("simulador", "agente"):
            arquivo = tmp_path / f"{nome}.yaml"
            if not arquivo.exists():
                arquivo.write_text(campos, encoding="utf-8")
        precos = tmp_path / "precos.yaml"
        precos.write_text(
            f"moeda: USD\nmodelos:\n  {MODELO}:\n    entrada_por_milhao: 0\n"
            f"    saida_por_milhao: {preco}\n  x:cloud:\n    entrada_por_milhao: 0\n"
            "    saida_por_milhao: 0\n",
            encoding="utf-8",
        )
        arquivos = ["--simulador", str(tmp_path / "simulador.yaml")]
        arquivos += ["--agente", str(tmp_path / "agente.yaml"), "--precos", str(precos)]
        return ferramenta.principal([*arquivos, *extras]), capsys.readouterr().err

    return _chamar


def _listar(*modelos):
    def _atender(conexao):
        conexao.ler_pedido()
        conexao.responder({"data": [{"id": modelo} for modelo in modelos]})

    return _atender


@pytest.mark.parametrize("url", ["https://api.exemplo.com/v1", "http://192.168.0.9:11434/v1"])
def test_recusa_servidor_de_fora_sem_consultar_a_rede(chamar, monkeypatch, url):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_, **__: pytest.fail("consultou a rede"))
    codigo, erro = chamar(url)
    assert codigo == 2
    assert erro.startswith("Erro: ")


def test_recusa_agente_de_fora_antes_de_qualquer_pedido(chamar, servidor_http, tmp_path):
    servidor = servidor_http(_listar(MODELO))
    (tmp_path / "agente.yaml").write_text(
        f"tipo: openai\nurl: http://192.168.0.9:1/v1\nmodelo: {MODELO}\nmax_entrada: 100\n"
        "max_saida: 50\n",
        encoding="utf-8",
    )
    codigo, erro = chamar(f"{servidor.url}/v1", "--agente-ollama")
    assert codigo == 2
    assert "192.168.0.9" in erro
    assert servidor.conexoes == 0


@pytest.mark.parametrize(
    ("mudanca", "trecho"),
    [
        ({"preco": 1}, "preço maior que zero"),
        ({"modelo": "sem-preco"}, "não está no arquivo de preços"),
        ({"modelo": "x:cloud"}, "nuvem"),
    ],
)
def test_recusa_modelo_pago_ou_da_nuvem_antes_de_qualquer_pedido(
    chamar, servidor_http, mudanca, trecho
):
    servidor = servidor_http(_listar(MODELO))
    codigo, erro = chamar(f"{servidor.url}/v1", **mudanca)
    assert codigo == 2
    assert trecho in erro
    assert servidor.conexoes == 0


def test_sem_ollama_diz_o_que_falta(chamar):
    with socket.create_server(("127.0.0.1", 0)) as escuta:
        porta = escuta.getsockname()[1]
    codigo, erro = chamar(f"http://127.0.0.1:{porta}/v1")
    assert codigo == 2
    assert "Abra o Ollama" in erro


def test_sem_o_modelo_diz_como_baixar_e_nao_baixa(chamar, servidor_http):
    servidor = servidor_http(_listar("outro"))
    codigo, erro = chamar(f"{servidor.url}/v1")
    assert codigo == 2
    assert f"ollama pull {MODELO}" in erro
    assert [(p.metodo, p.caminho) for p in servidor.pedidos] == [("GET", "/v1/models")]


@pytest.mark.parametrize("corpo", [b"<html>", {"data": None}, [], {"data": ["x"]}])
def test_servidor_que_nao_e_o_ollama(chamar, servidor_http, corpo):
    def _atender(conexao):
        conexao.ler_pedido()
        conexao.responder(corpo)

    codigo, erro = chamar(f"{servidor_http(_atender).url}/v1")
    assert codigo == 2
    assert "não parece ser o Ollama" in erro


def test_comando_usa_uma_conversa_por_vez():
    comum = ferramenta.montar_comando("crivo", Path("c"), Path("s.yaml"), Path("p.yaml"), "r", 7)
    assert comum == [
        *("crivo", "rodar", "c", "--simulador", "s.yaml", "--precos", "p.yaml"),
        *("--concorrencia", "1", "--rotulo", "r", "--semente", "7"),
    ]
    com_agente = ferramenta.montar_comando(
        "crivo", Path("c"), Path("s.yaml"), Path("p.yaml"), "r", 7, Path("a.yaml")
    )
    assert com_agente == [*comum, "--agente", "a.yaml", "--tempo-limite", "120"]


def _medida(**mudancas):
    campos = {
        "execucao_id": uuid.UUID(int=1),
        "estado": "concluida",
        "total": 20,
        "concluidas": 20,
        "encerramentos": {"satisfeito": 16, "desistiu": 4},
        "verificadas": 20,
        "invalidas": 3,
        "motivos": {"revelou_cedo": 3},
        "gasto": Decimal("0E-8"),
        "sem_custo": 0,
    }
    return ferramenta.Medida(**(campos | mudancas))


@pytest.mark.parametrize(("agente_llm", "sem_custo"), [(False, 1), (True, 99)])
def test_custo_do_agente_em_python_nao_e_cobrado(agente_llm, sem_custo):
    def _uso(papel, sem):
        return SimpleNamespace(papel=papel, sem_custo=sem)

    lado = SimpleNamespace(verificadas=3, invalidas=1, motivos={"inventou_fato": 0, "x": 1})
    resumo = SimpleNamespace(
        execucao_id=uuid.UUID(int=1),
        estado="concluida",
        total=3,
        concluidas=3,
        gasto=Decimal(0),
        papeis=(_uso("agente", 98), _uso("simulador", 1)),
        simulador={"A": lado},
    )
    medida = ferramenta.juntar(resumo, {"desistiu": 3}, agente_llm=agente_llm)
    assert medida.sem_custo == sem_custo
    assert (medida.verificadas, medida.invalidas, medida.motivos) == (3, 1, {"x": 1})


def test_execucao_completa_nao_tem_o_que_faltar():
    assert ferramenta.o_que_faltou(_medida(), exigir_desistencia=True) == []


@pytest.mark.parametrize(
    ("mudancas", "trecho"),
    [
        ({"concluidas": 19}, "19 de 20"),
        ({"estado": "interrompida"}, "20 de 20"),
        ({"encerramentos": {"desistiu": 1, "erro_simulador": 2}}, "`erro_simulador`: 2"),
        ({"encerramentos": {"desistiu": 1, "erro_agente": 1}}, "`erro_agente`: 1"),
        ({"encerramentos": {"satisfeito": 20}}, "`desistiu`"),
        ({"gasto": Decimal("0.01")}, "0.01"),
        ({"sem_custo": 1}, "1 chamadas de custo desconhecido"),
    ],
)
def test_cada_condicao_que_falta_e_dita(mudancas, trecho):
    (item,) = ferramenta.o_que_faltou(_medida(**mudancas), exigir_desistencia=True)
    assert trecho in item


def test_com_o_agente_do_ollama_a_desistencia_nao_e_exigida():
    medida = _medida(encerramentos={"satisfeito": 20})
    assert ferramenta.o_que_faltou(medida, exigir_desistencia=False) == []


def test_resumo_final():
    texto = ferramenta.descrever(_medida(), 61.4)
    assert "00000000-0000-0000-0000-000000000001" in texto
    assert "Encerramentos: desistiu 4, satisfeito 16" in texto
    assert "Simulador inválido: 3 de 20 (15%)" in texto
    assert "Tempo total: 61 s\nGasto: 0" in texto
    assert "Simulador inválido: 0 de 0\n" in ferramenta.descrever(
        _medida(verificadas=0, invalidas=0), 1
    )


def test_cenarios_do_agente_existem():
    assert all((ferramenta.CENARIOS / f"{n}.yaml").is_file() for n in ferramenta.CENARIOS_DO_AGENTE)
