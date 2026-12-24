"""Linha de comando. Só lê argumentos, chama o restante do Crivo e imprime."""

import json
import os
import re
import sys
import traceback
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from alembic.util import CommandError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.avisos import escolher_aviso
from crivo.banco.comparacao import ErroComparacao, Origem, carregar, ler_juiz
from crivo.banco.conexao import ErroBanco, criar_motor, exigir_banco_pronto, migrar
from crivo.banco.leitura import ErroLeitura, gravar, ler_respostas, preparar
from crivo.banco.modelos import Lado
from crivo.banco.resumo import Resumo, resumir
from crivo.calibracao import Calibracao, ErroCalibracao, motivos_nao_calibrado
from crivo.calibracao import de_json as calibracao_de_json
from crivo.cenarios import ErroCenario, carregar_conjunto
from crivo.cli_ptbr import Comando, Grupo, _limpar, executar_app
from crivo.clientes_medidos import aprovado
from crivo.comparacao import Comparacao, Entrada, EntradaJuiz, codigo_com_juiz, comparar_juiz
from crivo.comparacao import comparar as calcular
from crivo.config import Config, ErroConfiguracao
from crivo.config_remota import (
    ConfigAgente,
    ConfigHttp,
    ConfigJuiz,
    ConfigOpenAI,
    ConfigSimulador,
    carregar_agente_remoto,
    carregar_juiz,
    carregar_simulador,
    descrever,
)
from crivo.execucao import (
    CONCORRENCIA_MAXIMA,
    MOTIVO_USUARIO,
    REPETICOES_MAXIMAS,
    TEMPO_TURNO_MAXIMO,
    ConfigExecucao,
    ConversaConcluida,
    ErroExecucao,
    LadoConfig,
    continuar,
    criar,
)
from crivo.juiz import CRITERIOS_JUIZ
from crivo.painel.servidor import ErroPainel, abrir_soquete, criar_servidor
from crivo.participantes import simulador_para_json
from crivo.precos import MAXIMO_TOKENS, ErroPrecos, carregar_precos
from crivo.rede import Politica
from crivo.regra import (
    MARGEM_MAXIMA,
    MARGEM_MINIMA,
    MARGEM_PADRAO,
    ErroRegra,
    RegraComparacao,
)
from crivo.relatorio import (
    JuizRelatado,
    em_json,
    em_markdown,
    em_texto,
    juiz_em_texto,
    montar_cabecalho,
    sem_ordem,
)
from crivo.sinais import parada_ordenada
from crivo.texto_resumo import _dinheiro, formatar_resumo

CONCORRENCIA_PADRAO = 4
PORTA_PAINEL = 8765
CONEXOES_PAINEL = 5
PASTA_PADRAO = Path("cenarios/lanchonete")
# `resumo` e `leitura gravar` não usam nada do que veio depois desta versão do banco.
BANCO_DA_LEITURA = "0004"
PASTA_LEITURAS = Path("leituras")  # ignorada pelo git
LEITURA_MAXIMA = 1000
# Na comparação, 1 é regressão e 2 é "não dá para afirmar": o que falhou não pode ser confundido.
CODIGO_ERRO, CODIGO_ERRO_COMPARACAO = 2, 3
AGENTE_PADRAO = "crivo.demo.lanchonete:responder"
# Começos usados por provedores conhecidos. Em sk-, o número evita recusar um nome comum.
_CHAVE_CERTA = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-(?=[\w-]*[0-9])[\w-]{12,}|gsk_\w{20,}|(?:gh[opsu]|github_pat|hf)_\w{16,}"
    r"|(?:glpat|xox[abp])-[\w-]{16,}|AIza[\w-]{30,}|AKIA[0-9A-Z]{16}"
    r"|eyJ[\w-]{10,}\.[\w-]{10,}|Bearer\s+[\w.~+/-]{16,})",
    re.ASCII,
)
# Trecho sem separador, com maiúscula, minúscula e número, ou só hexadecimal.
_CHAVE_TALVEZ = re.compile(
    r"(?<![A-Za-z0-9])(?:(?=[A-Za-z]*[0-9])(?=[0-9A-Z]*[a-z])(?=[0-9a-z]*[A-Z])[A-Za-z0-9]{20,}"
    r"|[0-9a-f]{32,})(?![A-Za-z0-9])"
)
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
leitura = typer.Typer(
    cls=Grupo,
    help="Leitura do cliente simulado por uma pessoa.",
    no_args_is_help=True,
    rich_markup_mode=None,
)
app.add_typer(leitura, name="leitura")
juiz = typer.Typer(
    cls=Grupo,
    help="Avaliação das conversas por um modelo local.",
    no_args_is_help=True,
    rich_markup_mode=None,
)
app.add_typer(juiz, name="juiz")


def _escrever(texto: str = "", *, erro: bool = False) -> None:
    typer.echo("\n".join(sem_ordem(_limpar(linha)) for linha in texto.split("\n")), err=erro)


@contextmanager
def _erros_claros(continuar_com: str | None = None, *, codigo: int = CODIGO_ERRO) -> Iterator[None]:
    """Problema esperado sai com `codigo` e instrução, sem traceback.

    `continuar_com` é o comando que retoma a execução, se ela já existir.
    """
    proximo = f"\nPara continuar:\n  {continuar_com}" if continuar_com else ""
    try:
        yield
    except (
        ErroCenario,
        ErroConfiguracao,
        ErroConfiguracaoAgente,
        ErroBanco,
        ErroComparacao,
        ErroExecucao,
        ErroLeitura,
        ErroPainel,
        ErroPrecos,
        ErroRegra,
        ErroRelatorio,
    ) as erro:
        mensagem = str(erro)
        if isinstance(erro, ExecucaoParada):
            codigo = CODIGO_ERRO
    except (SQLAlchemyError, CommandError) as erro:
        # Sem o texto original, que pode trazer dados ou detalhes da conexão.
        mensagem = f"Falha no banco ({type(erro).__name__}). Confira CRIVO_BANCO_URL e a versão."
        mensagem += proximo
    except KeyboardInterrupt:
        _escrever(f"Interrompido.{proximo}", erro=True)
        raise typer.Exit(130) from None
    else:
        return
    _escrever(f"Erro: {mensagem}", erro=True)
    raise typer.Exit(codigo)


class ErroRelatorio(Exception):
    pass


class ExecucaoParada(ErroExecucao):
    """Parou no meio, e pode continuar. Para a comparação, ainda não dá para afirmar nada."""


class ComandoQueCompara(Comando):
    """Nada que falhe sai com 1 ou 2, que em uma comparação já são respostas.

    Uma exceção não prevista sairia com 1, e o CI a leria como regressão.
    """

    def _compara(self, argumentos: list[str]) -> bool:
        return self.name == "comparar" or "--comparar" in argumentos

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        ctx.meta["compara"] = self._compara(args)
        try:
            return super().parse_args(ctx, args)
        except typer.TyperException as erro:
            if ctx.meta["compara"]:
                erro.exit_code = CODIGO_ERRO_COMPARACAO
            raise

    def invoke(self, ctx: Any) -> Any:
        if not ctx.meta["compara"]:
            return super().invoke(ctx)
        try:
            return super().invoke(ctx)
        except typer.Exit:
            raise
        except typer.TyperException as erro:
            erro.exit_code = CODIGO_ERRO_COMPARACAO
            raise
        except Exception as erro:
            # Sem o texto original, que pode trazer dados.
            trecho = traceback.extract_tb(erro.__traceback__)[-1]
            onde = f"{Path(trecho.filename).name}, linha {trecho.lineno}"
            # A saída pode ser justo o que falhou, e o código ainda precisa sair certo.
            with suppress(OSError):
                _escrever(f"Erro: falha inesperada ({type(erro).__name__} em {onde}).", erro=True)
            raise typer.Exit(CODIGO_ERRO_COMPARACAO) from None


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


def _ler_id(valor: object) -> uuid.UUID:
    try:
        return uuid.UUID(str(valor))
    except ValueError:
        raise typer.BadParameter(
            "não é um id de execução; copie o que `crivo rodar` mostrou"
        ) from None


def _ler_criterio_juiz(valor: object) -> str:
    if valor in CRITERIOS_JUIZ:
        return str(valor)
    raise typer.BadParameter(f"use um destes: {', '.join(CRITERIOS_JUIZ)}")


def _ler_teto(valor: object) -> Decimal:
    texto = str(valor)
    if not re.fullmatch("[0-9]+([.,][0-9]+)?", texto):
        raise typer.BadParameter("use um valor maior que zero, sem separar milhares, como 1000,50")
    if re.fullmatch("[1-9][0-9]{0,2}[.,][0-9]{3}", texto):
        # Tanto pode ser mil quanto um: um teto errado gastaria mais do que o usuário quis.
        inteiro, decimais = re.split("[.,]", texto)
        raise typer.BadParameter(
            f"{texto} é ambíguo; escreva {inteiro}{decimais} ou {inteiro},{decimais}0"
        )
    teto = Decimal(texto.replace(",", "."))
    if not teto:
        raise typer.BadParameter("o teto precisa ser maior que zero")
    return teto


def _mostrar(conversa: ConversaConcluida, execucao: Resumo) -> None:
    resultado = conversa.resultado
    partes = [f"{resultado.cenario_id} (versão {conversa.versao})"]
    if "B" in execucao.agentes:
        partes.append(f"agente versão {conversa.lado}")
    if execucao.repeticoes > 1:
        partes.append(f"repetição {conversa.repeticao}")
    partes.append(f"encerramento: {resultado.encerramento}")
    _escrever(", ".join(partes))
    for veredito in conversa.vereditos:
        _escrever(f"  {_ROTULOS[veredito.resultado]} {veredito.criterio_id}")
        if veredito.resultado != "passou":
            _escrever(f"    {_limpar(veredito.evidencia)}")


def _conectar(
    config: Config | None = None, *, conexoes: int | None = None, desde: str | None = None
) -> Engine:
    url = (config or Config.carregar()).banco_url.get_secret_value()
    motor = criar_motor(url, conexoes=conexoes)
    exigir_banco_pronto(motor, desde=desde)
    return motor


def _conferir_segredo(texto: str | None, onde: str) -> None:
    """Recusa ou avisa, sem repetir o valor, se o texto que será gravado parece ter uma chave."""
    if texto is None:
        return
    como = (
        "Esse texto fica gravado no banco. Guarde a chave em uma variável CRIVO_CHAVE_* e "
        "informe só o nome dela em `chave_env`, no arquivo YAML."
    )
    if _CHAVE_CERTA.search(texto):
        raise ErroConfiguracaoAgente(f"{onde} tem uma chave de API. {como}")
    if _CHAVE_TALVEZ.search(texto):
        _escrever(f"Aviso: {onde} tem um trecho com cara de chave. {como}", erro=True)


def _conferir_arquivo(
    config: ConfigAgente | ConfigSimulador | ConfigJuiz, arquivo: str | Path
) -> None:
    _conferir_segredo(config.url, f"o campo url de {arquivo}")
    if not isinstance(config, ConfigHttp):
        _conferir_segredo(config.parametros.modelo, f"o campo modelo de {arquivo}")
    if isinstance(config, ConfigOpenAI):
        _conferir_segredo(config.instrucoes, f"o campo instrucoes de {arquivo}")


def _ler_simulador(arquivo: Path) -> ConfigSimulador:
    config = carregar_simulador(arquivo)
    _conferir_arquivo(config, arquivo)
    return config


def _ler_juiz(arquivo: Path) -> ConfigJuiz:
    config = carregar_juiz(arquivo)
    _conferir_arquivo(config, arquivo)
    return config


def _ler_lado(
    agente: str,
    modelo: str | None,
    max_entrada: int | None,
    max_saida: int | None,
    *,
    opcao_modelo: str = "--modelo",
) -> LadoConfig:
    """Lado do agente, que é MODULO:FUNCAO ou um arquivo YAML."""
    if Path(agente).suffix.lower() not in (".yaml", ".yml"):
        return LadoConfig(agente, modelo, max_entrada, max_saida)
    config = carregar_agente_remoto(Path(agente))
    _conferir_arquivo(config, agente)
    if isinstance(config, ConfigOpenAI):
        do_arquivo = config.parametros
        for opcao, valor, campo in (
            (opcao_modelo, modelo, "modelo"),
            ("--max-entrada", max_entrada, "max_entrada"),
            ("--max-saida", max_saida, "max_saida"),
        ):
            if valor not in (None, certo := getattr(do_arquivo, campo)):
                raise ErroConfiguracaoAgente(
                    f"{opcao} é {valor}, mas em {agente} o campo {campo} é {certo}. "
                    "Corrija o arquivo ou tire a opção."
                )
    return LadoConfig(descrever(config), modelo, max_entrada, max_saida, config)


def _anunciar_gasto(execucao: Resumo, teto: Decimal | None) -> None:
    """Diz o tamanho e o teto antes da primeira chamada que pode ser cobrada."""
    remoto = any(a.startswith(("http ", "openai ")) for a in execucao.agentes.values())
    teto = execucao.teto if teto is None else teto
    if execucao.modo != "llm" and not remoto and teto is None:
        return
    limite = "nenhum" if teto is None else _dinheiro(teto, execucao.moeda)
    faltam = execucao.total - execucao.concluidas
    _escrever(f"Conversas a fazer: {faltam}. Teto de gasto: {limite}.")


def _ler_resumo(motor: Engine, execucao_id: uuid.UUID) -> Resumo:
    with Session(motor) as sessao:
        resumo = resumir(sessao, execucao_id)
    if resumo is None:
        raise ErroExecucao(f"A execução {execucao_id} não existe neste banco.")
    return resumo


def _conduzir(
    motor: Engine,
    execucao: Resumo,
    *,
    politica: Politica,
    concorrencia: int,
    teto: Decimal | None = None,
    max_entrada: int | None = None,
    max_saida: int | None = None,
    margem: int | None = None,
    depois: str | None = None,
    codigo: int = CODIGO_ERRO,
) -> None:
    """Faz as conversas que faltam, mostra cada uma e termina com o resumo.

    `depois` é o comando a usar quando uma execução que parou terminar. `codigo` é o de erro.
    """
    comando = f"crivo retomar {execucao.execucao_id}"
    if concorrencia != CONCORRENCIA_PADRAO:  # não fica gravada na execução
        comando += f" --concorrencia {concorrencia}"
    seguinte = f"\nQuando terminar:\n  {depois}" if depois else ""
    with _erros_claros(comando + seguinte, codigo=codigo), parada_ordenada() as parar:
        _anunciar_gasto(execucao, teto)
        if margem is not None:
            _escrever(f"Margem da comparação, fixada agora: {_pontos_inteiros(margem)}.")
        final = continuar(
            motor,
            execucao.execucao_id,
            concorrencia=concorrencia,
            teto=teto,
            max_entrada=max_entrada,
            max_saida=max_saida,
            ao_concluir=lambda conversa: _mostrar(conversa, execucao),
            parar=parar,
            politica=politica,
        )
    _escrever()
    _escrever(formatar_resumo(_ler_resumo(motor, execucao.execucao_id)))
    _escrever()
    _escrever(escolher_aviso(execucao.agentes, simulado=execucao.modo != "llm"))
    if final.estado == "interrompida" and final.motivo == MOTIVO_USUARIO:
        _escrever(
            f"Interrompido. Conversas concluídas: {final.concluidas} de {final.total}.\n"
            f"Para continuar:\n  {comando}{seguinte}",
            erro=True,
        )
        raise typer.Exit(130)
    if final.estado != "concluida":
        if final.estado == "pausada_por_teto":
            proximo = f"Para continuar, troque VALOR por um teto maior:\n  {comando} --teto VALOR"
        elif "crie uma nova execução" in (final.motivo or ""):
            # A configuração fica gravada: corrigir o arquivo não muda esta execução.
            proximo = (
                "Corrija o arquivo do cliente simulado e crie outra execução com `crivo rodar`.\n"
                f"Só se a falha foi passageira, continue esta com:\n  {comando}"
            )
        else:
            proximo = f"Depois de corrigir a causa, continue com:\n  {comando}"
        raise ExecucaoParada(
            f"A execução {final.execucao_id} ficou como {final.estado.replace('_', ' ')}. "
            f"{final.motivo} Conversas já gravadas: {final.concluidas} de {final.total}.\n"
            f"{proximo}{seguinte}"
        )


Caminho = Annotated[
    Path, typer.Argument(metavar="CAMINHO", help="Arquivo ou pasta com os cenários.")
]
IdExecucao = Annotated[
    uuid.UUID,
    typer.Argument(
        metavar="EXECUCAO", parser=_ler_id, help="Id mostrado por rodar.", show_default=False
    ),
]
MaxEntrada = Annotated[
    int | None,
    typer.Option(
        metavar="N",
        parser=_ler_inteiro(1, MAXIMO_TOKENS),
        help="Máximo de tokens de entrada em uma chamada do agente.",
    ),
]
MaxSaida = Annotated[
    int | None,
    typer.Option(
        metavar="N",
        parser=_ler_inteiro(1, MAXIMO_TOKENS),
        help="Máximo de tokens de saída em uma chamada do agente.",
    ),
]
Teto = Annotated[
    Decimal | None,
    typer.Option(
        metavar="VALOR",
        parser=_ler_teto,
        help="Gasto máximo da execução, na moeda do arquivo de preços, como 1,50.",
    ),
]
PastaRelatorio = Annotated[
    Path | None,
    typer.Option(
        metavar="PASTA",
        help="Grava a comparação em Markdown e em JSON nessa pasta, como relatorios.",
    ),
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


def _pontos_inteiros(quantos: int) -> str:
    return "1 ponto percentual" if quantos == 1 else f"{quantos} pontos percentuais"


def _avisar_sem_conclusao(cenarios: int, config: ConfigExecucao) -> None:
    """Diz antes de gastar qualquer coisa que a comparação não vai poder concluir."""
    minimo = config.regra.minimo_cenarios
    if cenarios < minimo:
        _escrever(
            f"Aviso: a comparação não vai concluir. Ela pede ao menos {minimo} cenários; faltam "
            f"{minimo - cenarios}.",
            erro=True,
        )
    if config.simulador is not None and not aprovado(simulador_para_json(config.simulador)):
        _escrever(
            "Aviso: comparação não confiável, que não vai concluir. O cliente simulado por LLM "
            "não foi aprovado na medida. Use o cliente por roteiro, sem --simulador.",
            erro=True,
        )


@app.command(cls=ComandoQueCompara)
def rodar(
    caminho: Caminho = PASTA_PADRAO,
    agente: Annotated[
        str,
        typer.Option(
            metavar="AGENTE",
            help="Quem responde ao cliente: uma função Python, como modulo:funcao, ou um arquivo "
            ".yaml com um agente por HTTP ou por API compatível com OpenAI.",
        ),
    ] = AGENTE_PADRAO,
    agente_b: Annotated[
        str | None,
        typer.Option(
            metavar="AGENTE",
            help="Segunda versão, nas mesmas formas, para comparar com a primeira.",
        ),
    ] = None,
    simulador: Annotated[
        Path | None,
        typer.Option(
            metavar="ARQUIVO",
            help="Cliente simulado por LLM, em YAML. Sem isto, o cliente segue o roteiro.",
        ),
    ] = None,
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
    precos: Annotated[
        Path | None,
        typer.Option(metavar="ARQUIVO", help="Preços por modelo, como em precos.exemplo.yaml."),
    ] = None,
    modelo: Annotated[
        str | None,
        typer.Option(
            metavar="NOME",
            help="Modelo que o agente usa. Exige --precos. Com API da OpenAI, vem do arquivo.",
        ),
    ] = None,
    modelo_b: Annotated[
        str | None,
        typer.Option(metavar="NOME", help="Modelo da segunda versão, se for diferente."),
    ] = None,
    max_entrada: MaxEntrada = None,
    max_saida: MaxSaida = None,
    teto: Teto = None,
    margem: Annotated[
        int,
        typer.Option(
            metavar="N",
            parser=_ler_inteiro(MARGEM_MINIMA, MARGEM_MAXIMA),
            help="Queda tolerada na comparação, em pontos percentuais, de "
            f"{MARGEM_MINIMA} a {MARGEM_MAXIMA}. Não muda depois.",
        ),
    ] = MARGEM_PADRAO,
    criterio_juiz: Annotated[
        list[str] | None,
        typer.Option(
            metavar="ID",
            parser=_ler_criterio_juiz,
            help="Critério do juiz por LLM que poderá reprovar a versão nova, se estiver "
            f"calibrado: {' ou '.join(CRITERIOS_JUIZ)}. Repita para usar os dois. Não muda depois.",
        ),
    ] = None,
    com_comparacao: Annotated[
        bool,
        typer.Option("--comparar", help="No fim, compara as duas versões, como crivo comparar."),
    ] = False,
    relatorio: PastaRelatorio = None,
) -> None:
    """Conversa com o agente em cada cenário, avalia e grava no banco."""
    if com_comparacao and agente_b is None:
        raise typer.BadParameter("exige também --agente-b", param_hint="'--comparar'")
    if relatorio is not None and not com_comparacao:
        raise typer.BadParameter("exige também --comparar", param_hint="'--relatorio'")
    declarados = criterio_juiz or []
    if len(set(declarados)) != len(declarados):
        raise typer.BadParameter("o critério está repetido", param_hint="'--criterio-juiz'")
    codigo = CODIGO_ERRO_COMPARACAO if com_comparacao else CODIGO_ERRO
    if modelo_b is not None and agente_b is None:
        raise typer.BadParameter("exige também --agente-b", param_hint="'--modelo-b'")
    with _erros_claros(codigo=codigo):
        # Antes de qualquer mensagem que repita o nome do modelo.
        _conferir_segredo(modelo, "a opção --modelo")
        _conferir_segredo(modelo_b, "a opção --modelo-b")
    if precos is None and (sem_preco := modelo or modelo_b):
        raise typer.BadParameter(
            f"o modelo {sem_preco} não tem preço; informe o arquivo de preços com --precos",
            param_hint="'--modelo'" if modelo else "'--modelo-b'",
        )
    with _erros_claros(codigo=codigo):
        # Tudo o que pode ser recusado vem antes da primeira gravação.
        cenarios = carregar_conjunto(caminho)
        lados: dict[Lado, LadoConfig] = {"A": _ler_lado(agente, modelo, max_entrada, max_saida)}
        if agente_b is not None:
            lados["B"] = _ler_lado(
                agente_b, modelo_b, max_entrada, max_saida, opcao_modelo="--modelo-b"
            )
            if modelo_b is None and not isinstance(lados["B"].config, ConfigOpenAI):
                lados["B"] = replace(lados["B"], modelo=modelo)
        ambiente = Config.carregar()
        politica = Politica.de_texto(ambiente.hosts_permitidos)
        motor = _conectar(ambiente)
        config = ConfigExecucao(
            lados,
            rotulo=rotulo,
            semente=semente,
            repeticoes=repeticoes,
            tempo_turno=tempo_limite,
            teto=teto,
            precos=None if precos is None else carregar_precos(precos),
            simulador=None if simulador is None else _ler_simulador(simulador),
            regra=RegraComparacao(
                margem_pp=margem,
                versao=2 if declarados else 1,
                # Sempre na mesma ordem, seja qual for a da linha de comando.
                criterios_juiz=tuple(c for c in CRITERIOS_JUIZ if c in declarados),
            ),
        )
        execucao_id = criar(motor, cenarios, config, politica=politica)
        # Antes da primeira conversa: sem o id, não há como retomar depois de uma queda.
        _escrever(f"Execução: {execucao_id}")
        if declarados:
            _escrever(
                f"Critérios do juiz, fixados agora: {', '.join(config.regra.criterios_juiz)}."
            )
        depois = None
        if com_comparacao:
            _avisar_sem_conclusao(len(cenarios), config)
            depois = f"crivo comparar {execucao_id}"
            if relatorio is not None:
                depois += f' --relatorio "{relatorio}"'
        _conduzir(
            motor,
            _ler_resumo(motor, execucao_id),
            politica=politica,
            concorrencia=concorrencia,
            margem=margem,
            depois=depois,
            codigo=codigo,
        )
        if com_comparacao:
            _escrever()
            _comparar(motor, execucao_id, None, relatorio)


@app.command(cls=Comando)
def retomar(
    execucao: IdExecucao,
    concorrencia: Concorrencia = CONCORRENCIA_PADRAO,
    teto: Teto = None,
    max_entrada: MaxEntrada = None,
    max_saida: MaxSaida = None,
) -> None:
    """Faz as conversas que faltam em uma execução parada."""
    with _erros_claros():
        ambiente = Config.carregar()
        politica = Politica.de_texto(ambiente.hosts_permitidos)
        motor = _conectar(ambiente)
        antes = _ler_resumo(motor, execucao)
        if faltam := antes.total - antes.concluidas:
            _escrever(f"Conversas já concluídas: {antes.concluidas}. Faltam: {faltam}.")
        _conduzir(
            motor,
            antes,
            politica=politica,
            concorrencia=concorrencia,
            teto=teto,
            max_entrada=max_entrada,
            max_saida=max_saida,
        )


@app.command(cls=Comando)
def resumo(execucao: IdExecucao) -> None:
    """Mostra andamento, custo, tokens e latência de uma execução."""
    # Sem obter a trava: serve também com a execução em andamento.
    with _erros_claros():
        _escrever(formatar_resumo(_ler_resumo(_conectar(desde=BANCO_DA_LEITURA), execucao)))


def _criar_arquivos(conteudos: dict[Path, str]) -> None:
    """Cria todos ou nenhum, sem nunca trocar um que já existe."""
    criados: list[Path] = []
    try:
        for caminho, conteudo in conteudos.items():
            caminho.parent.mkdir(parents=True, exist_ok=True)
            with caminho.open("x", encoding="utf-8", newline="\n") as arquivo:
                criados.append(caminho)
                arquivo.write(conteudo)
    except OSError as erro:
        for criado in criados:
            criado.unlink(missing_ok=True)
        if isinstance(erro, FileExistsError):
            mensagem = (
                f"{caminho} já existe e pode ter respostas. Nada foi alterado. "
                "Use outra pasta com --pasta ou mude o nome do arquivo."
            )
        else:
            mensagem = f"Não foi possível gravar {caminho} ({type(erro).__name__})."
        raise ErroLeitura(mensagem) from None


def _gravar_relatorio(base: Path, conteudos: dict[str, str]) -> list[Path]:
    """Grava `base` com cada extensão. Quem lê vê o arquivo antigo ou o novo, nunca a metade."""
    gravados = []
    for extensao, conteudo in conteudos.items():
        caminho = base.with_name(base.name + extensao)
        provisorio = caminho.with_name(f"{caminho.name}.{os.getpid()}.parte")
        try:
            caminho.parent.mkdir(parents=True, exist_ok=True)
            provisorio.write_text(conteudo, encoding="utf-8", newline="\n")
            provisorio.replace(caminho)
        except OSError as erro:
            with suppress(OSError):
                provisorio.unlink(missing_ok=True)
            raise ErroRelatorio(
                f"Não foi possível gravar {caminho} ({type(erro).__name__})."
            ) from None
        gravados.append(caminho)
    return gravados


def _ler_calibracoes(arquivos: Sequence[Path]) -> tuple[dict[str, Calibracao], tuple[str, ...]]:
    """As calibrações por critério e o que há de errado com os arquivos.

    Um arquivo que não serve deixa o critério sem calibração, e não vira erro do comando: sem prova
    de que o juiz acerta, o resultado é o mesmo de não ter juiz.
    """
    lidas: dict[str, list[Calibracao]] = {}
    problemas = []
    for arquivo in arquivos:
        try:
            lida = calibracao_de_json(json.loads(arquivo.read_text(encoding="utf-8")))
        except OSError as erro:
            problemas.append(f"Não foi possível ler {arquivo} ({type(erro).__name__}).")
        except ErroCalibracao as erro:
            problemas.append(f"{arquivo} não serve: {erro}")
        except (ValueError, RecursionError):
            problemas.append(f"{arquivo} não é um JSON válido.")
        else:
            lidas.setdefault(lida.criterio, []).append(lida)
    for criterio, iguais in lidas.items():
        if len(iguais) > 1:
            problemas.append(f"Há mais de uma calibração do critério {criterio}.")
    return {c: iguais[0] for c, iguais in lidas.items() if len(iguais) == 1}, tuple(problemas)


def _consultar_juiz(
    sessao: Session,
    origem: Origem,
    entrada: Entrada,
    comparacao: Comparacao,
    config: ConfigJuiz,
    arquivos: Sequence[Path],
) -> JuizRelatado:
    """Junta o que o juiz já respondeu à comparação pronta. Nenhum modelo é chamado."""
    modelo = config.parametros.modelo
    lido = ler_juiz(sessao, origem, entrada, config)
    if lido.escondido:
        return JuizRelatado(modelo, comparacao.codigo, lido.escondido)
    calibracoes, problemas = _ler_calibracoes(arquivos)
    entradas, deste, mudou = [], {}, set()
    for id_, criterio in CRITERIOS_JUIZ.items():
        calibracao, versao = calibracoes.get(id_), lido.versoes[id_]
        motivos = motivos_nao_calibrado(
            calibracao, versao_juiz=versao or "desconhecido", pergunta=criterio.pergunta
        )
        if calibracao is None:
            motivos += problemas
        elif calibracao.versao_juiz != versao:
            mudou.add(id_)
        elif calibracao.pergunta == criterio.pergunta:
            deste[id_] = calibracao
        entradas.append(EntradaJuiz(id_, lido.conversas[id_], motivos))
    declarados = entrada.regra.criterios_juiz if entrada.regra else ()
    # O que ninguém declarou nem julgou só encheria a tela.
    com_algo = [
        e
        for e in entradas
        if e.criterio in declarados or any(c.resposta in ("passou", "falhou") for c in e.conversas)
    ]
    resultados = comparar_juiz(comparacao, com_algo or entradas, entrada.regra)
    return JuizRelatado(
        modelo=modelo,
        codigo=codigo_com_juiz(comparacao, resultados),
        versoes=lido.versoes,
        resultados=resultados,
        calibracoes=deste,
        mudou=frozenset(mudou),
    )


def _comparar(
    motor: Engine,
    base: uuid.UUID,
    nova: uuid.UUID | None,
    pasta: Path | None,
    juiz: ConfigJuiz | None = None,
    calibracoes: Sequence[Path] = (),
) -> NoReturn:
    """Mostra a comparação, grava o relatório e sai com o código do veredito."""
    with Session(motor) as sessao:
        origem, entrada = carregar(sessao, base, nova)
        comparacao = calcular(entrada)
        do_juiz = juiz and _consultar_juiz(sessao, origem, entrada, comparacao, juiz, calibracoes)
    cabecalho = montar_cabecalho(origem, entrada)
    _escrever(em_texto(cabecalho, comparacao, entrada.moeda))
    if do_juiz:
        _escrever(f"\n{juiz_em_texto(comparacao, do_juiz)}")
    _escrever(f"\n{cabecalho.aviso}")
    if pasta is not None:
        nome = "-".join(["comparacao", *(str(i)[:8] for i in (base, nova) if i is not None)])
        conteudos = {
            ".md": em_markdown(cabecalho, comparacao, entrada.moeda, do_juiz),
            ".json": em_json(cabecalho, comparacao, entrada.moeda, do_juiz),
        }
        for caminho in _gravar_relatorio(pasta / nome, conteudos):
            _escrever(f"Relatório: {caminho}")
    raise typer.Exit(do_juiz.codigo if do_juiz else comparacao.codigo)


@app.command(cls=ComandoQueCompara)
def comparar(
    base: Annotated[
        uuid.UUID,
        typer.Argument(
            metavar="BASE",
            parser=_ler_id,
            help="Execução com os lados A e B, ou a que serve de base.",
            show_default=False,
        ),
    ],
    nova: Annotated[
        uuid.UUID | None,
        typer.Argument(
            metavar="NOVA",
            parser=_ler_id,
            help="Execução da versão nova, se cada versão rodou na sua.",
            show_default=False,
        ),
    ] = None,
    juiz: Annotated[
        Path | None,
        typer.Option(
            metavar="ARQUIVO",
            help="Junta o que este juiz por LLM já respondeu em `crivo juiz reavaliar`. Ele só "
            "pode reprovar, e só se estiver calibrado e declarado antes.",
        ),
    ] = None,
    calibracao: Annotated[
        list[Path] | None,
        typer.Option(
            metavar="ARQUIVO",
            help="Calibração do juiz, em JSON. Repita para usar uma por critério.",
        ),
    ] = None,
    relatorio: PastaRelatorio = None,
) -> None:
    """Diz se a versão B piorou. Sai com 0 se não, 1 se sim, 2 se não dá para afirmar e 3 se
    houve erro."""
    if calibracao and juiz is None:
        raise typer.BadParameter("exige também --juiz", param_hint="'--calibracao'")
    with _erros_claros(codigo=CODIGO_ERRO_COMPARACAO):
        config = None if juiz is None else _ler_juiz(juiz)
        _comparar(_conectar(), base, nova, relatorio, config, calibracao or ())


@app.command(cls=Comando)
def painel(
    porta: Annotated[
        int,
        typer.Option(
            metavar="N",
            parser=_ler_inteiro(0, 65535),
            help="Porta do painel, de 0 a 65535; 0 escolhe uma livre.",
        ),
    ] = PORTA_PAINEL,
) -> None:
    """Mostra execuções e conversas no navegador, só nesta máquina, até Ctrl+C."""
    # Só aqui: o FastAPI atrasaria o começo de todos os outros comandos.
    from crivo.painel.app import criar_app

    with _erros_claros():
        motor = _conectar(conexoes=CONEXOES_PAINEL)
        with abrir_soquete(porta) as soquete:
            porta = soquete.getsockname()[1]
            servidor = criar_servidor(criar_app(motor, porta))
            _escrever(f"Painel aberto em http://127.0.0.1:{porta}")
            _escrever("Só esta máquina acessa. Para encerrar, pressione Ctrl+C.")
            # O Uvicorn termina os pedidos em andamento e só então repete o Ctrl+C.
            with suppress(KeyboardInterrupt):
                servidor.run(sockets=[soquete])
    _escrever("Painel encerrado.")


@leitura.command("preparar", cls=Comando)
def leitura_preparar(
    execucao: IdExecucao,
    quantidade: Annotated[
        int,
        typer.Option(
            metavar="N",
            parser=_ler_inteiro(1, LEITURA_MAXIMA),
            help=f"Máximo de conversas, de 1 a {LEITURA_MAXIMA}.",
        ),
    ] = 20,
    pasta: Annotated[
        Path, typer.Option(metavar="PASTA", help="Onde criar os dois arquivos.")
    ] = PASTA_LEITURAS,
) -> None:
    """Sorteia conversas e cria o arquivo para ler e o de respostas."""
    with _erros_claros():
        with Session(_conectar()) as sessao:
            material = preparar(sessao, execucao, quantidade)
        base = pasta / f"leitura-{str(execucao)[:8]}"
        texto, respostas = base.with_suffix(".md"), base.with_suffix(".yaml")
        _criar_arquivos({texto: material.texto, respostas: material.respostas})
    _escrever(f"Conversas escolhidas: {material.quantidade}.")
    if material.quantidade < quantidade:
        _escrever("A execução não tem outras que possam ser lidas.")
    _escrever(f"Leia: {texto}\nPreencha: {respostas}")
    _escrever(f'Depois, grave com:\n  crivo leitura gravar "{respostas}"')


@leitura.command("gravar", cls=Comando)
def leitura_gravar(
    arquivo: Annotated[
        Path,
        typer.Argument(
            metavar="ARQUIVO", help="Arquivo de respostas já preenchido.", show_default=False
        ),
    ],
) -> None:
    """Grava as respostas da leitura, todas ou nenhuma."""
    with _erros_claros():
        execucao_id, respostas = ler_respostas(arquivo)
        with Session(_conectar(desde=BANCO_DA_LEITURA)) as sessao, sessao.begin():
            quantas = gravar(sessao, execucao_id, respostas)
    _escrever(f"Respostas gravadas: {quantas}.\nPara comparar:\n  crivo resumo {execucao_id}")


def principal() -> None:
    # Saída redirecionada no Windows usaria a página de código local e perderia acentos.
    for saida in (sys.stdout, sys.stderr):
        saida.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(executar_app(app))


# No fim, porque os comandos do juiz usam o que está acima.
import crivo.cli_juiz  # noqa: E402, F401
