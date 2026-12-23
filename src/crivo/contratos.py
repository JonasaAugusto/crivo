"""Tipos compartilhados por conversa, avaliadores e banco."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from crivo.banco.modelos import PapelChamada

Papel = Literal["cliente", "agente"]
EstadoFala = Literal["continua", "satisfeito", "desistiu", "sem_saida"]
Encerramento = Literal["satisfeito", "desistiu", "sem_saida", "limite_turnos", "erro_agente"]
Resultado = Literal["passou", "falhou", "nao_avaliavel"]

# Modelo informado pelo cliente que segue o roteiro, sem LLM.
MODELO_ROTEIRO = "roteiro"


@dataclass(frozen=True)
class ChamadaFerramenta:
    nome: str
    argumentos: dict[str, Any]


@dataclass(frozen=True)
class Uso:
    """Modelo e tokens informados pelo próprio agente; None é "não informado"."""

    modelo: str | None = None
    tokens_entrada: int | None = None
    tokens_saida: int | None = None


@dataclass(frozen=True)
class RespostaAgente:
    texto: str
    chamadas: tuple[ChamadaFerramenta, ...] = ()
    uso: Uso | None = None


@dataclass(frozen=True)
class Turno:
    papel: Papel
    texto: str
    chamadas: tuple[ChamadaFerramenta, ...] = ()


@dataclass(frozen=True)
class FalaCliente:
    texto: str
    estado: EstadoFala
    uso: Uso | None = None


@dataclass(frozen=True)
class ContextoAgente:
    conversa_id: str
    semente: int
    historico: tuple[Turno, ...]
    estado: dict[str, Any]


@dataclass(frozen=True)
class ResultadoConversa:
    cenario_id: str
    semente: int
    turnos: tuple[Turno, ...]
    encerramento: Encerramento
    estado_final: dict[str, Any]
    erro: str | None = None


@dataclass(frozen=True)
class Veredito:
    criterio_id: str
    tipo: str
    resultado: Resultado
    evidencia: str
    avaliador_versao: str


class SessaoAgente(Protocol):
    def responder(self, mensagem: str, historico: tuple[Turno, ...]) -> RespostaAgente: ...

    def encerrar(self) -> dict[str, Any]:
        """Encerra a sessão e devolve o estado final."""
        ...


class AgenteTestado(Protocol):
    def abrir(self, conversa_id: str, semente: int) -> SessaoAgente: ...


class UsuarioSimulado(Protocol):
    def falar(self, historico: tuple[Turno, ...]) -> FalaCliente: ...


class PararConversa(Exception):
    """A conversa não pode continuar por um motivo do Crivo. Nunca é erro do agente."""


class ComUso(Protocol):
    @property
    def uso(self) -> Uso | None: ...


class Medidor(Protocol):
    def medir[T: ComUso](self, papel: "PapelChamada", turno: int, chamada: Callable[[], T]) -> T:
        """Executa a chamada uma vez, com reserva e registro próprios.

        Uma nova tentativa é outra chamada a `medir`. O erro da chamada se propaga como veio; o
        do próprio medidor é sempre PararConversa.
        """
        ...
