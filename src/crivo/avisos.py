"""Avisos fixos sobre o que o resultado de uma execução não prova."""

from collections.abc import Mapping

AVISO = "Modo simulado: verifica a plataforma, não mede qualidade de LLM."
AVISO_ROTEIRO = "Cliente por roteiro, sem LLM: as falas são fixas e não representam clientes reais."
AVISO_LLM = (
    "Cliente simulado por LLM: o resultado compara versões sob este simulador e não prevê o "
    "sucesso com clientes reais."
)


def escolher_aviso(agentes: Mapping[str, str], *, simulado: bool) -> str:
    """`agentes` é a descrição do agente de cada lado."""
    if not simulado:
        return AVISO_LLM
    # O endereço vem depois do tipo; em MODULO:FUNCAO não há espaço.
    if any(agente.startswith("openai ") for agente in agentes.values()):
        return AVISO_ROTEIRO
    return AVISO
