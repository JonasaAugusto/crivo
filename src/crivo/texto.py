"""Comparação de texto usada pelo roteiro e pelos avaliadores."""

import unicodedata


def normalizar(texto: str) -> str:
    """Remove acentos, ignora maiúsculas e junta espaços."""
    decomposto = unicodedata.normalize("NFKD", texto.casefold())
    sem_acentos = "".join(c for c in decomposto if not unicodedata.combining(c))
    return " ".join(sem_acentos.split())
