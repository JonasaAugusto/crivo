"""Ajuda e erros de uso do Typer em português do Brasil.

O Typer embute o Click e escreve vários textos direto no código, sem tradução. Aqui a ajuda é
montada por classes próprias, e os erros são reescritos a partir da classe e dos atributos deles.
Os textos comparados são os do Typer 0.29.5; o que não for reconhecido vira um texto genérico.
"""

import re
import unicodedata
from typing import Any

import typer
import typer.core

_TIPOS = {
    "bool": "verdadeiro ou falso",
    "datetime": "data",
    "directory": "pasta",
    "file": "arquivo",
    "float": "número",
    "int": "inteiro",
    "path": "caminho",
    "str": "texto",
}


def _limpar(texto: str) -> str:
    """Troca caracteres de controle por espaço: o texto recebido não pode comandar o terminal."""
    return "".join(
        " " if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") else c for c in texto
    )


def _opcoes_aceitas(parametro: Any, ctx: Any) -> str | None:
    if parametro is None or not parametro.type_descriptor.is_choice or not parametro.show_choices:
        return None
    return parametro.display_type(ctx).strip("<>").replace("|", ", ")


def _tipo(parametro: Any, original: str) -> str:
    descritor = parametro.type_descriptor
    if descritor.is_choice or descritor.is_datetime:
        return original
    nome = original.strip("<>").removesuffix(" range")
    return f"<{_TIPOS.get(nome, 'valor')}>"


def _linha_da_ajuda(parametro: Any, ctx: Any) -> tuple[str, str] | None:
    linha = parametro.get_help_record(ctx)
    if linha is None:
        return None
    nome, ajuda = linha
    original = parametro.display_type(ctx)
    if parametro.param_type_name == "argument" and parametro.metavar:
        nome = nome.removesuffix(f" {original}")
    elif parametro.metavar is None:
        nome = nome.replace(original, _tipo(parametro, original), 1)

    # O Typer acrescenta "[env var: ...; default: ...; required]" depois do texto do Crivo.
    texto = parametro.help or ""
    extras = ajuda[len(texto) :]
    extras = extras.replace("env var: ", "variável de ambiente: ", 1)
    extras = extras.replace("default: (dynamic)", "default: (calculado)", 1)
    extras = extras.replace("default: ", "padrão: ", 1)
    if parametro.required:
        extras = extras.removesuffix("required]") + "obrigatório]"
    return nome, texto + extras


def _escrever_parametros(comando: Any, ctx: Any, formatador: Any) -> None:
    for tipo, titulo in (("argument", "Argumentos"), ("option", "Opções")):
        linhas = [
            linha
            for parametro in comando.get_params(ctx)
            if parametro.param_type_name == tipo and (linha := _linha_da_ajuda(parametro, ctx))
        ]
        if linhas:
            with formatador.section(titulo):
                formatador.write_dl(linhas)


class _EmPortugues:
    """Parte comum a comandos e grupos."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # O Rich tem os próprios textos em inglês.
        self.rich_markup_mode = None
        if self.options_metavar == "[OPTIONS]":
            self.options_metavar = "[OPÇÕES]"

    def get_help_option(self, ctx: Any) -> Any:
        opcao = super().get_help_option(ctx)
        if opcao is not None:
            opcao.help = "Mostra esta ajuda e sai."
        return opcao

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)
        except typer.TyperException as erro:
            # O Typer não informa o contexto quando falta ou sobra o valor de uma opção.
            if getattr(erro, "ctx", ctx) is None:
                erro.ctx = ctx
            raise

    def format_usage(self, ctx: Any, formatter: Any) -> None:
        partes = " ".join(self.collect_usage_pieces(ctx))
        formatter.write_usage(ctx.command_path, partes, prefix="Uso: ")

    def format_options(self, ctx: Any, formatter: Any) -> None:
        _escrever_parametros(self, ctx, formatter)


class Comando(_EmPortugues, typer.core.TyperCommand):
    pass


class Grupo(_EmPortugues, typer.core.TyperGroup):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.subcommand_metavar == "COMMAND [ARGS]...":
            self.subcommand_metavar = "COMANDO [ARGUMENTOS]..."

    def format_options(self, ctx: Any, formatter: Any) -> None:
        super().format_options(ctx, formatter)
        self.format_commands(ctx, formatter)

    def format_commands(self, ctx: Any, formatter: Any) -> None:
        comandos = {
            nome: comando
            for nome in self.list_commands(ctx)
            if (comando := self.get_command(ctx, nome)) and not comando.hidden
        }
        if comandos:
            limite = formatter.width - 6 - max(map(len, comandos))
            with formatter.section("Comandos"):
                formatter.write_dl([(n, c.get_short_help_str(limite)) for n, c in comandos.items()])


def _criado_pelo_typer(erro: BaseException) -> bool:
    """Diz se o erro nasceu dentro do Typer; se não, a mensagem é do Crivo, já em português."""
    trecho = erro.__traceback__
    while trecho is not None and trecho.tb_next is not None:
        trecho = trecho.tb_next
    modulo = trecho.tb_frame.f_globals.get("__name__", "") if trecho else ""
    return modulo.split(".")[0] == "typer"


def _nome_do_parametro(erro: Any) -> str:
    if erro.param_hint is not None:
        dica = erro.param_hint
        return dica if isinstance(dica, str) else " / ".join(map(repr, dica))
    if erro.param is None:
        return ""
    if erro.param.param_type_name == "option":
        return " / ".join(map(repr, erro.param.opts))
    return repr(erro.param.metavar or erro.param.name)


def _parametro_ausente(erro: Any) -> str:
    argumento = erro.param is not None and erro.param.param_type_name == "argument"
    mensagem = f"falta {'o argumento' if argumento else 'a opção'} {_nome_do_parametro(erro)}"
    aceitas = _opcoes_aceitas(erro.param, erro.ctx)
    return f"{mensagem}; use {aceitas}" if aceitas else mensagem


def _valor_invalido(erro: Any) -> str:
    if _criado_pelo_typer(erro):
        aceitas = _opcoes_aceitas(erro.param, erro.ctx)
        motivo = f"valor não aceito; use {aceitas}" if aceitas else "valor não aceito"
    else:
        motivo = erro.message
    nome = _nome_do_parametro(erro)
    return f"valor inválido para {nome}: {motivo}" if nome else f"valor inválido: {motivo}"


def _opcao_inexistente(erro: Any) -> str:
    mensagem = f"opção inexistente: {erro.option_name!r}"
    if erro.possibilities:
        mensagem += f". Você quis dizer {', '.join(map(repr, sorted(erro.possibilities)))}?"
    return mensagem


def _opcao_mal_usada(erro: Any) -> str:
    opcao = f"a opção {erro.option_name!r}"
    if erro.message.endswith(" does not take a value."):
        return f"{opcao} não recebe valor"
    if erro.message.endswith(" requires an argument."):
        return f"{opcao} precisa de um valor"
    if achado := re.search(r" requires (\d+) arguments\.$", erro.message):
        return f"{opcao} precisa de {achado[1]} valores"
    return f"uso incorreto d{opcao}"


# Só para os erros em que o Typer não guarda os dados em atributos.
_USOS = [
    (re.compile(padrao, re.DOTALL), mensagem)
    for padrao, mensagem in (
        (r"Missing command\.", "falta o comando"),
        (
            r"No such command (.+)\. Did you mean (.+)\?",
            "comando inexistente: {}. Você quis dizer {}?",
        ),
        (r"No such command (.+)\.", "comando inexistente: {}"),
        (r"Got unexpected extra argument\(s\) \((.*)\)", "argumento a mais: {}"),
        (r"Argument (.+) takes (\d+) values\.", "o argumento {} precisa de {} valores"),
    )
]


def _outro_uso(erro: Any) -> str:
    if not _criado_pelo_typer(erro):
        return erro.message
    for padrao, mensagem in _USOS:
        if achado := padrao.fullmatch(erro.message):
            return mensagem.format(*achado.groups())
    return "uso incorreto do comando"


# Pelo nome, porque o Typer só publica a classe base e BadParameter.
_FORMATOS = {
    "MissingParameter": _parametro_ausente,
    "BadParameter": _valor_invalido,
    "NoSuchOption": _opcao_inexistente,
    "BadOptionUsage": _opcao_mal_usada,
    "FileError": lambda erro: f"não foi possível abrir o arquivo {erro.ui_filename!r}",
    "UsageError": _outro_uso,
}


def _mensagem(erro: typer.TyperException) -> str:
    for classe in type(erro).__mro__:
        if formatar := _FORMATOS.get(classe.__name__):
            return formatar(erro)
    return "falha ao executar o comando" if _criado_pelo_typer(erro) else erro.message


def _mostrar_erro(erro: typer.TyperException) -> None:
    ctx = getattr(erro, "ctx", None)
    if type(erro).__name__ == "NoArgsIsHelpError":
        typer.echo(ctx.get_help(), err=True)
        return
    if ctx is not None:
        typer.echo(ctx.get_usage(), err=True)
        if ctx.command.get_help_option(ctx) is not None:
            ajuda = f"{ctx.command_path} {ctx.help_option_names[0]}"
            typer.echo(f"Veja a ajuda com '{ajuda}'.", err=True)
        typer.echo(err=True)
    typer.echo(f"Erro: {_limpar(_mensagem(erro))}", err=True)


def executar_app(app: typer.Typer, argumentos: list[str] | None = None) -> int:
    """Executa a CLI e devolve o código de saída. Sem argumentos, usa os do processo."""
    try:
        # Neste modo, o Typer devolve o código de `Exit` e propaga os erros de uso. Ctrl+C (130)
        # e saída fechada (1) continuam tratados por ele.
        retorno = app(args=argumentos, standalone_mode=False)
    except typer.TyperException as erro:
        _mostrar_erro(erro)
        return erro.exit_code
    except typer.Abort:  # também cobre EOFError
        typer.echo("Cancelado.", err=True)
        return 1
    except SystemExit as saida:
        if isinstance(saida.code, int):
            return saida.code
        raise
    return retorno if type(retorno) is int else 0
