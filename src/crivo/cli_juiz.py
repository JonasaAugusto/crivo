"""Comandos do juiz por LLM. Só reavalia o que já está gravado: nenhuma conversa é criada.

Nenhuma mensagem de `reavaliar` diz quantas conversas passaram ou falharam. Quem ainda vai rotular
seria influenciado.
"""

import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from itertools import batched, groupby
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from crivo.banco.julgamento import (
    ErroJulgamento,
    JulgamentoLido,
    Pendente,
    Pendentes,
    gravar,
    historico,
    pendentes,
    resultado_do_juiz_escondido,
)
from crivo.banco.modelos import Conversa
from crivo.cli import (
    _ROTULOS,
    IdExecucao,
    _conectar,
    _conferir_segredo,
    _erros_claros,
    _escrever,
    juiz,
)
from crivo.cli_ptbr import Comando, _limpar
from crivo.config_remota import ConfigJuiz, carregar_juiz
from crivo.execucao import ErroExecucao
from crivo.juiz import CRITERIOS_JUIZ, criar_cliente, julgar, versao_juiz
from crivo.ollama_local import ErroOllama, ModeloUnico
from crivo.rede import Cortado, ErroRede
from crivo.sinais import parada_ordenada

POR_LOTE = 10  # conversas julgadas até descarregar o modelo
MOSTRAR_A_CADA = 10  # julgamentos


def _ler_conversa(valor: object) -> uuid.UUID:
    try:
        return uuid.UUID(str(valor))
    except ValueError:
        raise typer.BadParameter("não é um id de conversa") from None


def _ler_criterio(valor: object) -> str:
    if valor in CRITERIOS_JUIZ:
        return str(valor)
    raise typer.BadParameter(f"use um destes: {', '.join(CRITERIOS_JUIZ)}")


ArquivoJuiz = Annotated[
    Path,
    typer.Option(
        "--juiz",
        metavar="ARQUIVO",
        help="Juiz por modelo local, em YAML, como em exemplos.",
        show_default=False,
    ),
]


def _ler_juiz(arquivo: Path) -> ConfigJuiz:
    config = carregar_juiz(arquivo)
    _conferir_segredo(config.url, f"o campo url de {arquivo}")
    _conferir_segredo(config.parametros.modelo, f"o campo modelo de {arquivo}")
    return config


@juiz.command("reavaliar", cls=Comando)
def reavaliar(
    execucao: IdExecucao,
    arquivo: ArquivoJuiz,
    criterio: Annotated[
        str | None,
        typer.Option(
            metavar="ID",
            parser=_ler_criterio,
            help=f"Só um dos critérios: {', '.join(CRITERIOS_JUIZ)}. Sem isto, todos.",
        ),
    ] = None,
) -> None:
    """Julga as conversas já gravadas, sem criar nenhuma e sem trocar julgamento antigo."""
    criterios = [CRITERIOS_JUIZ[criterio]] if criterio else list(CRITERIOS_JUIZ.values())
    comando = f'crivo juiz reavaliar {execucao} --juiz "{arquivo}"'
    if criterio:
        comando += f" --criterio {criterio}"
    with _erros_claros(comando), _falhas_do_juiz(comando):
        config = _ler_juiz(arquivo)
        motor = _conectar()
        with Session(motor) as sessao:
            # Só para recusar antes de falar com o Ollama; a versão do juiz ainda não é conhecida.
            pendentes(sessao, execucao, (), {})
        modelo = ModeloUnico(config.url, config.parametros.modelo)
        digest = modelo._conferir_modelo()  # sem entrar: pode não haver nada a julgar
        versoes = {c.id: versao_juiz(config, digest, c) for c in criterios}
        with Session(motor) as sessao:
            faltam = pendentes(sessao, execucao, criterios, versoes)
        _anunciar(faltam)
        if faltam.itens:
            _julgar_tudo(motor, modelo, config, digest, versoes, faltam.itens)


@contextmanager
def _falhas_do_juiz(comando: str) -> Iterator[None]:
    """Execução recusada, Ollama ou rede: a mensagem deles, com o comando para continuar."""
    try:
        yield
    except ErroJulgamento as erro:
        raise ErroExecucao(str(erro)) from None
    except (ErroOllama, ErroRede) as erro:
        partes = [str(erro), *getattr(erro, "__notes__", [])]
        raise ErroExecucao(
            f"{' '.join(partes)}\nO que já foi julgado está gravado. Para continuar:\n  {comando}"
        ) from None


def _anunciar(faltam: Pendentes) -> None:
    _escrever(f"Julgamentos a fazer: {len(faltam.itens)}.")
    for quantas, motivo in (
        (faltam.erro_simulador, "o cliente simulado falhou"),
        (faltam.sem_atendente, "o atendente não disse nada"),
    ):
        if quantas:
            _escrever(f"Conversas fora, porque {motivo}: {quantas}.")


def _julgar_tudo(
    motor: Engine,
    modelo: ModeloUnico,
    config: ConfigJuiz,
    digest: str,
    versoes: dict[str, str],
    itens: tuple[Pendente, ...],
) -> None:
    feitos = recusados = 0
    por_conversa = (list(grupo) for _, grupo in groupby(itens, key=lambda item: item.conversa))
    for lote in batched(por_conversa, POR_LOTE):
        # Entrar pode levar minutos esperando outro trabalho. Fora da parada ordenada, o Ctrl+C
        # sai na hora, e ainda não há nada nosso na memória. Já a saída fica dentro dela, para o
        # modelo ser mesmo descarregado.
        modelo.__enter__()
        with parada_ordenada() as parar, ExitStack() as saida:
            saida.push(modelo)
            if modelo.digest != digest:
                raise ErroOllama("o modelo foi trocado no Ollama durante o trabalho.")
            cliente = criar_cliente(config, corte=parar)
            for item in (item for conversa in lote for item in conversa):
                if not parar.is_set() and not modelo.folga():
                    raise ErroOllama("a memória livre está no fim. Feche algum programa.")
                try:
                    # Sem transação aberta durante o pedido, que pode levar minutos.
                    parecer = None if parar.is_set() else julgar(cliente, item.criterio, item.item)
                except Cortado:
                    parecer = None
                if parecer is None:
                    break
                with Session(motor) as sessao, sessao.begin():
                    gravar(
                        sessao,
                        item.conversa,
                        item.criterio,
                        parecer,
                        versao=versoes[item.criterio.id],
                        config=config,
                        digest=digest,
                    )
                feitos += 1
                recusados += parecer.resultado is None
                if feitos % MOSTRAR_A_CADA == 0 and feitos < len(itens):
                    _escrever(_andamento(feitos, len(itens), recusados))
        if parar.is_set() and feitos < len(itens):
            _escrever(_andamento(feitos, len(itens), recusados))
            raise KeyboardInterrupt
    _escrever(_andamento(feitos, len(itens), recusados))


def _andamento(feitos: int, total: int, recusados: int) -> str:
    return f"Julgamentos feitos: {feitos} de {total}. Respostas recusadas: {recusados}."


@juiz.command("mostrar", cls=Comando)
def mostrar(
    conversa: Annotated[
        uuid.UUID,
        typer.Argument(
            metavar="CONVERSA",
            parser=_ler_conversa,
            help="Id da conversa, como aparece no relatório da comparação.",
            show_default=False,
        ),
    ],
) -> None:
    """Mostra tudo o que os juízes já responderam sobre uma conversa, com a prova."""
    with _erros_claros():
        with Session(_conectar()) as sessao:
            execucao = sessao.scalar(select(Conversa.execucao_id).where(Conversa.id == conversa))
            if execucao is None:
                raise ErroExecucao(f"A conversa {conversa} não existe neste banco.")
            if escondido := resultado_do_juiz_escondido(sessao, [execucao]):
                raise ErroExecucao(escondido)
            lidos = historico(sessao, conversa)
        if not lidos:
            _escrever("Nenhum juiz avaliou esta conversa.")
        # Um critério que saiu do código continua no histórico, depois dos atuais.
        for criterio in dict.fromkeys([*CRITERIOS_JUIZ, *(lido.criterio for lido in lidos)]):
            if deste := [lido for lido in lidos if lido.criterio == criterio]:
                _escrever(f"{criterio}: não calibrado, não reprova o CI")
                for lido in deste:
                    _escrever(_descrever(lido))


def _descrever(lido: JulgamentoLido) -> str:
    quando = lido.criado_em.astimezone().strftime("%d/%m/%Y às %H:%M")
    linhas = [f"  {quando}, {_uma_linha(lido.modelo)}, versão {_uma_linha(lido.versao_juiz)}"]
    if lido.resultado is None:
        linhas.append(f"    RESPOSTA RECUSADA: {_uma_linha(lido.motivo_recusa)}")
    else:
        linhas.append(f"    {_ROTULOS[lido.resultado]}, pela fala {lido.turno}:")
        linhas.append(f"      {_uma_linha(lido.trecho)}")
    return "\n".join(linhas)


def _uma_linha(texto: str) -> str:
    """Sem controle e sem quebra: um trecho não pode imitar outra linha desta tela."""
    return " ".join(_limpar(texto).split())
