"""Clientes por LLM que passaram na medida de `docs/cliente-simulado.md`.

Quem não está aqui ainda conversa, mas não pode sustentar uma comparação entre dois agentes. A
aprovação vale para o conjunto inteiro: mudou o modelo, um parâmetro, o prompt ou o verificador, a
medida é outra.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ClienteMedido:
    modelo: str
    temperatura: float
    contexto: int
    raciocinio: str | None
    versao_prompt: str
    versao_verificador: str
    medido_em: str  # AAAA-MM-DD
    execucoes: tuple[str, ...]  # contra a lanchonete e contra o agente hostil


# Só entra aqui quem passou em todos os critérios de `ferramentas/medir_cliente.py`.
CLIENTES_MEDIDOS: tuple[ClienteMedido, ...] = ()

_CONFERIDOS = (
    "modelo",
    "temperatura",
    "contexto",
    "raciocinio",
    "versao_prompt",
    "versao_verificador",
)


def aprovado(simulador_json: Mapping[str, Any] | None) -> bool:
    """Recebe o que a execução gravou em `simulador`. Campo que falta conta como diferente."""
    if simulador_json is None or any(campo not in simulador_json for campo in _CONFERIDOS):
        return False
    return any(
        all(simulador_json[campo] == getattr(medido, campo) for campo in _CONFERIDOS)
        for medido in CLIENTES_MEDIDOS
    )
