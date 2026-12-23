"""Linha de comando. Só lê argumentos, chama o restante do Crivo e imprime."""

import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from alembic.util import CommandError
from sqlalchemy.exc import SQLAlchemyError

from crivo.adaptadores import AgenteFuncao, ErroConfiguracaoAgente, carregar_agente
from crivo.banco.conexao import ErroBanco, criar_motor, exigir_banco_pronto, migrar
from crivo.cenarios import ErroCenario, carregar_conjunto
from crivo.config import Config, ErroConfiguracao
from crivo.execucao import ConversaConcluida, ErroExecucao, executar

AVISO = "Modo simulado: verifica a plataforma, não mede qualidade de LLM."
PASTA_PADRAO = Path("cenarios/lanchonete")
AGENTE_PADRAO = "crivo.demo.lanchonete:responder"
_ROTULOS = {"passou": "PASSOU", "falhou": "FALHOU", "nao_avaliavel": "NÃO AVALIÁVEL"}

app = typer.Typer(
    help="Testa agentes conversacionais com clientes simulados.",
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    rich_markup_mode=None,
)
banco = typer.Typer(help="Prepara o PostgreSQL.", no_args_is_help=True, rich_markup_mode=None)
app.add_typer(banco, name="banco")


def _limpar(texto: str) -> str:
    """Troca caracteres de controle por espaço: a fala do agente não pode comandar o terminal."""
    return "".join(
        " " if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") else c for c in texto
    )


def _escrever(texto: str = "", *, erro: bool = False) -> None:
    typer.echo("\n".join(_limpar(linha) for linha in texto.split("\n")), err=erro)


@contextmanager
def _erros_claros() -> Iterator[None]:
    """Problema esperado sai com código 2 e instrução, sem traceback."""
    try:
        yield
    except (ErroCenario, ErroConfiguracao, ErroConfiguracaoAgente, ErroBanco, ErroExecucao) as erro:
        mensagem = str(erro)
    except (SQLAlchemyError, CommandError) as erro:
        # Sem o texto original, que pode trazer dados ou detalhes da conexão.
        mensagem = f"Falha no banco ({type(erro).__name__}). Confira CRIVO_BANCO_URL e a versão."
    except KeyboardInterrupt:
        _escrever("Interrompido.", erro=True)
        raise typer.Exit(130) from None
    else:
        return
    _escrever(f"Erro: {mensagem}", erro=True)
    raise typer.Exit(2)


def _carregar_agente(referencia: str) -> AgenteFuncao:
    # Como em `python -m`: permite usar um arquivo da pasta atual.
    pasta = str(Path.cwd())
    if pasta not in sys.path:
        sys.path.insert(0, pasta)
    return carregar_agente(referencia)


def _ler_semente(valor: str) -> int:
    try:
        return int(valor)
    except ValueError:
        raise typer.BadParameter("a semente precisa ser um número inteiro") from None


def _mostrar(conversa: ConversaConcluida) -> None:
    resultado = conversa.resultado
    _escrever(
        f"{resultado.cenario_id} (versão {conversa.versao}), encerramento: {resultado.encerramento}"
    )
    for veredito in conversa.vereditos:
        _escrever(f"  {_ROTULOS[veredito.resultado]} {veredito.criterio_id}")
        if veredito.resultado != "passou":
            _escrever(f"    {_limpar(veredito.evidencia)}")


Caminho = Annotated[
    Path, typer.Argument(metavar="CAMINHO", help="Arquivo ou pasta com os cenários.")
]


@app.command()
def validar(caminho: Caminho = PASTA_PADRAO) -> None:
    """Confere os cenários, sem usar o banco."""
    with _erros_claros():
        cenarios = carregar_conjunto(caminho)
    for cenario in cenarios:
        _escrever(f"{cenario.id}: válido, critérios: {len(cenario.criterios)}")
    _escrever(f"Cenários válidos: {len(cenarios)}")


@banco.command("migrar")
def banco_migrar() -> None:
    """Cria ou atualiza as tabelas."""
    with _erros_claros():
        motor = criar_motor(Config.carregar().banco_url.get_secret_value())
        migrar(motor)
    _escrever("Banco atualizado.")


@app.command()
def rodar(
    caminho: Caminho = PASTA_PADRAO,
    agente: Annotated[
        str, typer.Option(metavar="MODULO:FUNCAO", help="Função que responde ao cliente.")
    ] = AGENTE_PADRAO,
    semente: Annotated[
        int,
        typer.Option(
            metavar="N", parser=_ler_semente, help="Mesma semente, mesmas falas do cliente."
        ),
    ] = 42,
    rotulo: Annotated[
        str | None, typer.Option(metavar="TEXTO", help="Nome para achar a execução depois.")
    ] = None,
) -> None:
    """Conversa com o agente em cada cenário, avalia e grava no banco."""
    with _erros_claros():
        # Tudo o que pode ser recusado vem antes da primeira gravação.
        cenarios = carregar_conjunto(caminho)
        funcao = _carregar_agente(agente)
        motor = criar_motor(Config.carregar().banco_url.get_secret_value())
        exigir_banco_pronto(motor)
        resumo = executar(
            motor,
            cenarios,
            funcao,
            referencia=agente,
            rotulo=rotulo,
            semente=semente,
            ao_concluir=_mostrar,
        )
    _escrever()
    _escrever(
        f"Conversas: {resumo.conversas}. Critérios que passaram: {resumo.criterios_passaram}. "
        f"Critérios que falharam: {resumo.criterios_falharam}."
    )
    _escrever(f"Execução: {resumo.execucao_id}")
    _escrever(AVISO)


def principal() -> None:
    # Saída redirecionada no Windows usaria a página de código local e perderia acentos.
    for saida in (sys.stdout, sys.stderr):
        saida.reconfigure(encoding="utf-8", errors="replace")
    app()
