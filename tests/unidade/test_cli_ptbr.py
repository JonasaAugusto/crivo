import errno
import io
import re
import sys
from enum import Enum
from pathlib import Path
from typing import Annotated

import pytest
import typer

from crivo.cli import app as app_crivo
from crivo.cli_ptbr import Comando, Grupo, executar_app

INGLES_NA_AJUDA = re.compile(
    r"Usage|Options|OPTIONS|Arguments|Commands|COMMAND|ARGS|default:|required|env var"
    r"|dynamic|DEPRECATED|Show this|<(path|int|str|float|file|directory)\b"
)
INGLES_NO_ERRO = re.compile(
    r"Error:|Usage|Try|Invalid|No such|Missing|Did you|Possible|unexpected|requires|Input should"
    r"|does not|Value|not one of|Aborted"
)


class Cor(Enum):
    AZUL = "azul"
    VERDE = "verde"


def falhar_ao_ler(valor):
    raise ValueError("the value is wrong")


def recusar(valor):
    raise typer.BadParameter("explicação do Crivo")


def criar_app():
    app = typer.Typer(cls=Grupo, add_completion=False)

    @app.command(cls=Comando)
    def tudo(
        nome: str,
        idade: int,
        pasta: Annotated[Path, typer.Option(exists=True, help="Uma pasta.")] = Path(),
        nota: Annotated[int, typer.Option(min=1, max=5)] = 3,
        cor: Cor = Cor.AZUL,
        ligado: bool = False,
        par: tuple[int, int] = (1, 2),
        externo: Annotated[int, typer.Option(parser=falhar_ao_ler)] = None,
        proprio: Annotated[int, typer.Option(parser=recusar)] = None,
        ambiente: Annotated[str, typer.Option(envvar="X_TESTE", show_envvar=True)] = "a",
    ) -> None: ...

    @app.command(cls=Comando)
    def obrigatoria(cor: Annotated[Cor, typer.Option()]) -> None: ...

    @app.command(cls=Comando)
    def sair(codigo: int) -> None:
        raise typer.Exit(codigo)

    @app.command(cls=Comando)
    def levantar(nome: str) -> None:
        raise {
            "eof": EOFError(),
            "abort": typer.Abort(),
            "ctrl-c": KeyboardInterrupt(),
            "epipe": OSError(errno.EPIPE, "Broken pipe"),
            "crivo": typer.TyperException("mensagem do Crivo"),
        }[nome]

    return app


@pytest.fixture
def executar(capsys):
    def _executar(*argumentos, app=None):
        codigo = executar_app(app or criar_app(), list(argumentos))
        saida = capsys.readouterr()
        return codigo, saida.out, saida.err

    return _executar


def caminhos(comando, prefixo=()):
    yield prefixo, comando
    for nome, filho in getattr(comando, "commands", {}).items():
        yield from caminhos(filho, (*prefixo, nome))


# Percorre o que estiver registrado: um comando novo sem `cls=Comando` falha aqui.
COMANDOS = dict(caminhos(typer.main.get_command(app_crivo)))


@pytest.mark.parametrize("caminho", COMANDOS, ids=lambda c: " ".join(c) or "raiz")
def test_ajuda_de_todo_comando_em_portugues(executar, caminho):
    assert isinstance(COMANDOS[caminho], (Comando, Grupo))
    codigo, saida, _ = executar(*caminho, "--help", app=app_crivo)
    assert codigo == 0
    assert not INGLES_NA_AJUDA.search(saida), saida
    for trecho in ("Uso: ", "[OPÇÕES]", "Opções:", "Mostra esta ajuda e sai."):
        assert trecho in saida


def test_ajuda_mostra_argumentos_comandos_e_padrao(executar):
    raiz = executar("--help", app=app_crivo)[1]
    assert "COMANDO [ARGUMENTOS]..." in raiz
    assert "Comandos:" in raiz
    rodar = executar("rodar", "--help", app=app_crivo)[1]
    assert "Argumentos:" in rodar
    assert "[padrão:" in rodar


def test_ajuda_traduz_tipos_e_extras(executar):
    saida = " ".join(executar("tudo", "--help")[1].split())
    assert not INGLES_NA_AJUDA.search(saida), saida
    for trecho in (
        "nome <texto> [obrigatório]",
        "idade <inteiro> [obrigatório]",
        "--pasta <caminho> Uma pasta. [padrão: .]",
        "--nota <inteiro> [padrão: 3; 1<=x<=5]",
        "--cor <azul|verde> [padrão: azul]",
        "variável de ambiente: X_TESTE; padrão: a",
    ):
        assert trecho in saida


@pytest.mark.parametrize(
    ("argumentos", "mensagem"),
    [
        (["tudo", "--xyz"], "opção inexistente: '--xyz'"),
        (
            ["tudo", "--ligad"],
            "opção inexistente: '--ligad'. Você quis dizer '--ligado', '--no-ligado'?",
        ),
        (["zzz"], "comando inexistente: 'zzz'"),
        (["tud"], "comando inexistente: 'tud'. Você quis dizer 'tudo'?"),
        (["tudo", "a", "1", "b", "c"], "argumento a mais: b c"),
        (["tudo", "--nota"], "a opção '--nota' precisa de um valor"),
        (["tudo", "--par", "1"], "a opção '--par' precisa de 2 valores"),
        (["tudo", "--ligado=1"], "a opção '--ligado' não recebe valor"),
        (["tudo"], "falta o argumento 'nome'"),
        (["obrigatoria"], "falta a opção '--cor'; use azul, verde"),
        (["tudo", "a", "x"], "valor inválido para 'idade': valor não aceito"),
        (["tudo", "a", "1", "--nota", "9"], "valor inválido para '--nota': valor não aceito"),
        (
            ["tudo", "a", "1", "--cor", "rosa"],
            "valor inválido para '--cor': valor não aceito; use azul, verde",
        ),
        (
            ["tudo", "a", "1", "--pasta", "nao-existe"],
            "valor inválido para '--pasta': valor não aceito",
        ),
        (["tudo", "a", "1", "--externo", "1"], "valor inválido para '--externo': valor não aceito"),
        (
            ["tudo", "a", "1", "--proprio", "1"],
            "valor inválido para '--proprio': explicação do Crivo",
        ),
        ([], "falta o comando"),
    ],
)
def test_erro_de_uso_em_portugues(executar, argumentos, mensagem):
    codigo, saida, erro = executar(*argumentos)
    assert codigo == 2
    assert saida == ""
    assert erro.splitlines()[-1] == f"Erro: {mensagem}"
    assert "Uso: " in erro
    assert "Veja a ajuda com '" in erro
    assert not INGLES_NO_ERRO.search(erro), erro


def test_mensagem_desconhecida_do_typer_nao_aparece(executar):
    app = typer.Typer(cls=Grupo, add_completion=False)

    @app.command(cls=Comando)
    def a(ctx: typer.Context) -> None:
        ctx.fail("Something new happened")

    @app.command(cls=Comando)
    def b() -> None: ...

    codigo, _, erro = executar("a", app=app)
    assert codigo == 2
    assert erro.endswith("Erro: uso incorreto do comando\n")


@pytest.mark.parametrize("grupo", [[], ["banco"]])
def test_sem_argumentos_mostra_a_ajuda_com_saida_2(executar, grupo):
    codigo, _, erro = executar(*grupo, app=app_crivo)
    assert codigo == 2
    assert erro.startswith("Uso: ")
    assert "Erro" not in erro


@pytest.mark.parametrize(
    "argumentos",
    [["\x1b[2J\u202e"], ["tudo", "--\x1b[2J\u202e"], ["tudo", "a", "1", "\x1b[2J\u202e"]],
)
def test_valor_repetido_nao_controla_o_terminal(executar, argumentos):
    erro = executar(*argumentos)[2]
    assert "[2J" in erro
    assert "\x1b" not in erro
    assert "\u202e" not in erro


@pytest.mark.parametrize("codigo", [0, 2, 130])
def test_codigo_de_exit_e_mantido(executar, codigo):
    assert executar("sair", str(codigo)) == (codigo, "", "")


@pytest.mark.parametrize(
    ("nome", "codigo", "mensagem"),
    [
        ("eof", 1, "Cancelado."),
        ("abort", 1, "Cancelado."),
        ("ctrl-c", 130, ""),
        ("crivo", 1, "Erro: mensagem do Crivo"),
    ],
)
def test_interrupcoes(executar, nome, codigo, mensagem):
    obtido, _, erro = executar("levantar", nome)
    assert (obtido, erro.strip()) == (codigo, mensagem)


def test_saida_fechada_sai_com_1(monkeypatch):
    # O Typer troca as saídas do processo neste caso; o monkeypatch as devolve.
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    assert executar_app(criar_app(), ["levantar", "epipe"]) == 1
    assert sys.stderr.getvalue() == ""
