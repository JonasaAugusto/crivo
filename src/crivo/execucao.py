"""Executa os cenários em sequência, avalia e grava cada conversa."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crivo.avaliadores import avaliar
from crivo.banco.fila import (
    ExecucaoEmUso,
    concluir_tarefa,
    criar_tarefas,
    planejar_tarefas,
    recuperar_tarefas,
    retirar_tarefa,
    trava_execucao,
)
from crivo.banco.modelos import Lado
from crivo.banco.repositorio import DadosLado, criar_execucao, mudar_estado, registrar_versao
from crivo.cenarios import Cenario
from crivo.contratos import AgenteTestado, ResultadoConversa, Veredito
from crivo.conversa import conversar
from crivo.isolamento import AgenteIsolado
from crivo.precos import TabelaPrecos, conferir_declaracao
from crivo.usuario_simulado import UsuarioRoteirizado

# A coluna é BIGINT com sinal.
SEMENTE_MINIMA, SEMENTE_MAXIMA = -(2**63), 2**63 - 1
REPETICOES_MAXIMAS = 50
TEMPO_TURNO_MAXIMO = 600


class ErroExecucao(Exception):
    pass


@dataclass(frozen=True)
class LadoConfig:
    """Uma versão do agente e o que foi declarado sobre as chamadas dela."""

    agente: str
    modelo: str | None = None
    max_entrada: int | None = None
    max_saida: int | None = None


@dataclass(frozen=True)
class ConfigExecucao:
    lados: dict[Lado, LadoConfig]  # só A, ou A e B
    rotulo: str | None = None
    semente: int = 42
    repeticoes: int = 1
    tempo_turno: int = 60
    teto: Decimal | None = None
    precos: TabelaPrecos | None = None


class AgenteGerenciado(AgenteTestado, Protocol):
    def iniciar(self) -> None: ...

    def matar(self) -> None:
        """Corta o que estiver em andamento. É o único método chamado de outra thread."""
        ...

    def fechar(self) -> None: ...


# Recebe a referência e o tempo limite por turno, em segundos.
FabricaAgente = Callable[[str, int], AgenteGerenciado]


def agente_isolado(referencia: str, tempo_turno: int) -> AgenteGerenciado:
    return AgenteIsolado(referencia, tempo_turno=tempo_turno)


@dataclass(frozen=True)
class ConversaConcluida:
    versao: int
    resultado: ResultadoConversa
    vereditos: list[Veredito]


@dataclass(frozen=True)
class ResumoExecucao:
    execucao_id: uuid.UUID
    conversas: int
    criterios_passaram: int
    criterios_falharam: int


def _conferir_faixa(nome: str, valor: int, minimo: int, maximo: int) -> None:
    if not minimo <= valor <= maximo:
        raise ErroExecucao(f"{nome} precisa ficar entre {minimo} e {maximo}.")


def _conferir_cenarios(cenarios: list[Cenario]) -> None:
    if not cenarios:
        raise ErroExecucao("Nenhum cenário para rodar.")
    sem_roteiro = [c.id for c in cenarios if c.roteiro is None]
    if sem_roteiro:
        raise ErroExecucao(
            f"O modo simulado exige o campo roteiro. Falta em: {', '.join(sem_roteiro)}."
        )


def _conferir(cenarios: list[Cenario], semente: int) -> None:
    _conferir_faixa("A semente", semente, SEMENTE_MINIMA, SEMENTE_MAXIMA)
    _conferir_cenarios(cenarios)


def criar(
    motor: Engine,
    cenarios: list[Cenario],
    config: ConfigExecucao,
    *,
    fabrica: FabricaAgente = agente_isolado,
) -> uuid.UUID:
    """Confere tudo, grava a execução com a fila completa e devolve o id. Não conversa.

    Tudo o que pode ser recusado é recusado antes da primeira gravação, inclusive um agente que
    não carrega. Lança ErroExecucao, ErroPrecos ou ErroConfiguracaoAgente.
    """
    if set(config.lados) not in ({"A"}, {"A", "B"}):
        raise ErroExecucao("A execução precisa do lado A, sozinho ou com o lado B.")
    _conferir_faixa("A semente", config.semente, SEMENTE_MINIMA, SEMENTE_MAXIMA)
    _conferir_faixa("O número de repetições", config.repeticoes, 1, REPETICOES_MAXIMAS)
    _conferir_faixa("O tempo limite, em segundos,", config.tempo_turno, 1, TEMPO_TURNO_MAXIMO)
    _conferir_cenarios(cenarios)
    for lado in config.lados.values():
        conferir_declaracao(
            modelo=lado.modelo,
            max_entrada=lado.max_entrada,
            max_saida=lado.max_saida,
            tabela=config.precos,
            teto=config.teto,
        )
    for lado in config.lados.values():
        agente = fabrica(lado.agente, config.tempo_turno)
        try:
            agente.iniciar()
        finally:
            agente.fechar()

    precos = config.precos
    try:
        with Session(motor) as sessao, sessao.begin():
            # Em ordem de id, como pede registrar_versao.
            ordenados = sorted(cenarios, key=lambda c: c.id)
            versoes = [(c.id, registrar_versao(sessao, c).id) for c in ordenados]
            execucao_id = criar_execucao(
                sessao,
                lados={nome: DadosLado(**vars(lado)) for nome, lado in config.lados.items()},
                rotulo=config.rotulo,
                semente=config.semente,
                repeticoes=config.repeticoes,
                tempo_turno_s=config.tempo_turno,
                teto=config.teto,
                **({} if precos is None else {"moeda": precos.moeda, "precos": precos.para_json()}),
            ).id
            planejadas = planejar_tarefas(
                versoes,
                semente=config.semente,
                lados=tuple(sorted(config.lados)),
                repeticoes=config.repeticoes,
            )
            criar_tarefas(sessao, execucao_id, planejadas)
    except SQLAlchemyError as erro:
        raise ErroExecucao(
            f"Falha ao criar a execução no banco ({type(erro).__name__}). Nada foi gravado."
        ) from erro
    return execucao_id


def _interromper(motor: Engine, execucao_id: uuid.UUID, erro: BaseException) -> bool:
    """Devolve à fila o que ficou pela metade. Só pode ser usada com a trava da execução."""
    if isinstance(erro, KeyboardInterrupt):
        motivo = "Interrompida pelo usuário."
    else:
        # Só o tipo: a mensagem pode trazer o SQL com o conteúdo da conversa.
        motivo = f"Erro no Crivo: {type(erro).__name__}."
    try:
        with Session(motor) as sessao, sessao.begin():
            recuperar_tarefas(sessao, execucao_id)
            mudar_estado(sessao, execucao_id, "interrompida", motivo)
    except (SQLAlchemyError, ValueError):
        return False
    return True


def executar(
    motor: Engine,
    cenarios: list[Cenario],
    agente: AgenteTestado,
    *,
    referencia: str,
    rotulo: str | None,
    semente: int,
    ao_concluir: Callable[[ConversaConcluida], None] | None = None,
) -> ResumoExecucao:
    """Roda cada cenário uma vez, em ordem de id, tirando as conversas da fila.

    Cada conversa tem sua própria transação, aberta só depois da avaliação: uma falha não desfaz
    as anteriores, e nenhuma transação fica aberta enquanto o agente responde.
    """
    _conferir(cenarios, semente)
    cenarios = sorted(cenarios, key=lambda c: c.id)
    try:
        with Session(motor) as sessao, sessao.begin():
            versoes = [(c, registrar_versao(sessao, c)) for c in cenarios]
            por_versao = {v.id: (c, v.numero) for c, v in versoes}
            execucao_id = criar_execucao(
                sessao, lados={"A": DadosLado(referencia)}, rotulo=rotulo, semente=semente
            ).id
            planejadas = planejar_tarefas(
                [(c.id, v.id) for c, v in versoes], semente=semente, lados=("A",), repeticoes=1
            )
            criar_tarefas(sessao, execucao_id, planejadas)
    except SQLAlchemyError as erro:
        raise ErroExecucao(
            f"Falha ao criar a execução no banco ({type(erro).__name__}). Nada foi gravado."
        ) from erro

    passaram = falharam = gravadas = 0
    marcada = False
    try:
        with trava_execucao(motor, execucao_id):
            try:
                while True:
                    with Session(motor) as sessao, sessao.begin():
                        tarefa = retirar_tarefa(sessao, execucao_id)
                    if tarefa is None:
                        break
                    cenario, numero = por_versao[tarefa.cenario_versao_id]
                    resultado = conversar(
                        cenario,
                        agente,
                        UsuarioRoteirizado(cenario, tarefa.semente),
                        # Com a tentativa, um agente que guarda estado não mistura duas delas.
                        conversa_id=f"{execucao_id}:{tarefa.id}:{tarefa.tentativa}",
                        semente=tarefa.semente,
                    )
                    vereditos = avaliar(cenario, resultado)
                    with Session(motor) as sessao, sessao.begin():
                        concluir_tarefa(sessao, tarefa, resultado, vereditos)
                    gravadas += 1
                    acertos = sum(v.resultado == "passou" for v in vereditos)
                    passaram += acertos
                    falharam += len(vereditos) - acertos
                    if ao_concluir is not None:
                        ao_concluir(ConversaConcluida(numero, resultado, vereditos))
                with Session(motor) as sessao, sessao.begin():
                    mudar_estado(sessao, execucao_id, "concluida")
            except BaseException as erro:
                # Inclui Ctrl+C, e acontece antes de soltar a trava: depois, outro processo já
                # poderia ter retirado tarefas desta execução.
                marcada = _interromper(motor, execucao_id, erro)
                raise
    except ExecucaoEmUso as erro:
        raise ErroExecucao(str(erro)) from erro
    except SQLAlchemyError as erro:
        estado = "ficou como interrompida" if marcada else "não pôde ser marcada como interrompida"
        raise ErroExecucao(
            f"Falha ao gravar no banco ({type(erro).__name__}). A execução {execucao_id} {estado}; "
            f"conversas já gravadas: {gravadas} de {len(cenarios)}."
        ) from erro
    return ResumoExecucao(execucao_id, gravadas, passaram, falharam)
