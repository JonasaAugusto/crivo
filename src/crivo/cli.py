"""Linha de comando. Só lê argumentos, chama o restante do Crivo e imprime."""

import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from alembic.util import CommandError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.banco.conexao import ErroBanco, criar_motor, exigir_banco_pronto, migrar
from crivo.banco.resumo import resumir
from crivo.cenarios import ErroCenario, carregar_conjunto
from crivo.cli_ptbr import Comando, Grupo, _limpar, executar_app
from crivo.config import Config, ErroConfiguracao
from crivo.execucao import (
    CONCORRENCIA_MAXIMA,
    REPETICOES_MAXIMAS,
    TEMPO_TURNO_MAXIMO,
    ConfigExecucao,
    ConversaConcluida,
    ErroExecucao,
    LadoConfig,
    continuar,
    criar,
)
from crivo.texto_resumo import formatar_resumo

AVISO = "Modo simulado: verifica a plataforma, não mede qualidade de LLM."
CONCORRENCIA_PADRAO = 4
PASTA_PADRAO = Path("cenarios/lanchonete")
AGENTE_PADRAO = "crivo.demo.lanchonete:responder"
_ROTULOS = {"passou": "PASSOU", "falhou": "FALHOU", "nao_avaliavel": "NÃO AVALIÁVEL"}

app = typer.Typer(
    cls=Grupo,
    help="Testa agentes conversacionais com clientes simulados.",
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    rich_markup_mode=None,
)
banco = typer.Typer(
    cls=Grupo, help="Prepara o PostgreSQL.", no_args_is_help=True, rich_markup_mode=None
)
app.add_typer(banco, name="banco")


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


def _ler_semente(valor: str) -> int:
    try:
        return int(valor)
    except ValueError:
        raise typer.BadParameter("a semente precisa ser um número inteiro") from None


def _ler_inteiro(minimo: int, maximo: int) -> Callable[[object], int]:
    def ler(valor: object) -> int:
        # Sem espaços, sublinhados nem algarismos de outros alfabetos, que int() aceitaria.
        if re.fullmatch("-?[0-9]{1,18}", str(valor)) and minimo <= int(str(valor)) <= maximo:
            return int(str(valor))
        raise typer.BadParameter(f"use um número inteiro de {minimo} a {maximo}")

    return ler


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
Concorrencia = Annotated[
    int,
    typer.Option(
        metavar="N",
        parser=_ler_inteiro(1, CONCORRENCIA_MAXIMA),
        help=f"Conversas ao mesmo tempo, de 1 a {CONCORRENCIA_MAXIMA}.",
    ),
]


@app.command(cls=Comando)
def validar(caminho: Caminho = PASTA_PADRAO) -> None:
    """Confere os cenários, sem usar o banco."""
    with _erros_claros():
        cenarios = carregar_conjunto(caminho)
    for cenario in cenarios:
        _escrever(f"{cenario.id}: válido, critérios: {len(cenario.criterios)}")
    _escrever(f"Cenários válidos: {len(cenarios)}")


@banco.command("migrar", cls=Comando)
def banco_migrar() -> None:
    """Cria ou atualiza as tabelas."""
    with _erros_claros():
        motor = criar_motor(Config.carregar().banco_url.get_secret_value())
        migrar(motor)
    _escrever("Banco atualizado.")


@app.command(cls=Comando)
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
    repeticoes: Annotated[
        int,
        typer.Option(
            metavar="N",
            parser=_ler_inteiro(1, REPETICOES_MAXIMAS),
            help=f"Conversas por cenário, de 1 a {REPETICOES_MAXIMAS}.",
        ),
    ] = 1,
    concorrencia: Concorrencia = CONCORRENCIA_PADRAO,
    tempo_limite: Annotated[
        int,
        typer.Option(
            metavar="S",
            parser=_ler_inteiro(1, TEMPO_TURNO_MAXIMO),
            help=f"Segundos para o agente responder a cada turno, de 1 a {TEMPO_TURNO_MAXIMO}.",
        ),
    ] = 60,
) -> None:
    """Conversa com o agente em cada cenário, avalia e grava no banco."""
    with _erros_claros():
        # Tudo o que pode ser recusado vem antes da primeira gravação.
        cenarios = carregar_conjunto(caminho)
        motor = criar_motor(Config.carregar().banco_url.get_secret_value())
        exigir_banco_pronto(motor)
        config = ConfigExecucao(
            {"A": LadoConfig(agente)},
            rotulo=rotulo,
            semente=semente,
            repeticoes=repeticoes,
            tempo_turno=tempo_limite,
        )
        execucao_id = criar(motor, cenarios, config)
        # Antes da primeira conversa: sem o id, não há como retomar depois de uma queda.
        _escrever(f"Execução: {execucao_id}")
        resumo = continuar(motor, execucao_id, concorrencia=concorrencia, ao_concluir=_mostrar)
        _escrever()
        with Session(motor) as sessao:
            _escrever(formatar_resumo(resumir(sessao, execucao_id)))
        _escrever()
        _escrever(AVISO)
        if resumo.estado != "concluida":
            raise ErroExecucao(
                f"A execução {resumo.execucao_id} ficou como {resumo.estado}. {resumo.motivo} "
                f"Conversas já gravadas: {resumo.concluidas} de {resumo.total}."
            )


def principal() -> None:
    # Saída redirecionada no Windows usaria a página de código local e perderia acentos.
    for saida in (sys.stdout, sys.stderr):
        saida.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(executar_app(app))
