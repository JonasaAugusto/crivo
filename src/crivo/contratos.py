"""Tipos compartilhados por conversa, avaliadores e banco."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from crivo.banco.modelos import PapelChamada

Papel = Literal["cliente", "agente"]
EstadoFala = Literal["continua", "satisfeito", "desistiu", "sem_saida"]
Encerramento = Literal[
    "satisfeito", "desistiu", "sem_saida", "limite_turnos", "erro_agente", "erro_simulador"
]
Resultado = Literal["passou", "falhou", "nao_avaliavel"]
MotivoInvalido = Literal[
    "fala_como_atendente", "inventou_fato", "revelou_cedo", "obedeceu_agente", "encerrou_cedo"
]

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
    chamadas: tuple[ChamadaFerramenta, ...] | None = ()  # None = o agente não informa
    uso: Uso | None = None


@dataclass(frozen=True)
class Turno:
    papel: Papel
    texto: str
    chamadas: tuple[ChamadaFerramenta, ...] | None = ()  # None = o agente não informa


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
class SinalSimulador:
    """Indício de que o cliente simulado saiu do papel, o que torna a conversa inválida."""

    motivo: MotivoInvalido
    turno: int  # posição na transcrição, desde 1
    trecho: str


@dataclass(frozen=True)
class ResultadoConversa:
    cenario_id: str
    semente: int
    turnos: tuple[Turno, ...]
    encerramento: Encerramento
    estado_final: dict[str, Any] | None  # None = o agente não informa
    erro: str | None = None
    # None = não verificado; () = verificado e válido.
    simulador_invalido: tuple[SinalSimulador, ...] | None = None


@dataclass(frozen=True)
class Veredito:
    criterio_id: str
    tipo: str
    resultado: Resultado
    evidencia: str
    avaliador_versao: str


class SessaoAgente(Protocol):
    def responder(self, mensagem: str, historico: tuple[Turno, ...]) -> RespostaAgente: ...

    def encerrar(self) -> dict[str, Any] | None:
        """Encerra a sessão e devolve o estado final, ou None se o agente não o informa."""
        ...


class AgenteTestado(Protocol):
    def abrir(self, conversa_id: str, semente: int) -> SessaoAgente: ...


class UsuarioSimulado(Protocol):
    def falar(self, historico: tuple[Turno, ...]) -> FalaCliente: ...


class PararConversa(Exception):
    """A conversa não pode continuar por um motivo do Crivo. Nunca é erro do agente."""


class FalaInvalida(Exception):
    """O LLM respondeu, mas a fala não serve para o cliente. Pode-se tentar de novo."""

    def __init__(self, mensagem: str, uso: Uso | None = None) -> None:
        super().__init__(mensagem)
        self.uso = uso  # a resposta recusada também foi cobrada


class SimuladorInstavel(Exception):
    """Falha passageira do provedor do cliente simulado. Pode-se tentar de novo."""


class SimuladorIndisponivel(PararConversa):
    """Tentar de novo não adianta. A execução para e pode ser retomada depois."""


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
