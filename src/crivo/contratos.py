"""Tipos compartilhados por conversa, avaliadores e banco."""

from dataclasses import dataclass
from typing import Any, Literal, Protocol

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
