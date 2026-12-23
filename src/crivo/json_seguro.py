"""Números que o JSON e o JSONB do PostgreSQL não representam."""

import math
from typing import Any

NAO_FINITO = "$numero_nao_finito"


def marcar_nao_finitos(valor: Any) -> Any:
    """Troca NaN e infinitos por uma marca visível, como `{"$numero_nao_finito": "NaN"}`.

    Virar null, zero ou texto simples esconderia o problema; a marca não se confunde com um
    valor comum e aparece na evidência e na consulta ao banco.
    """
    if isinstance(valor, float) and not math.isfinite(valor):
        nome = "NaN" if math.isnan(valor) else "Infinity" if valor > 0 else "-Infinity"
        return {NAO_FINITO: nome}
    if isinstance(valor, dict):
        return {chave: marcar_nao_finitos(item) for chave, item in valor.items()}
    if isinstance(valor, list | tuple):
        return [marcar_nao_finitos(item) for item in valor]
    return valor
