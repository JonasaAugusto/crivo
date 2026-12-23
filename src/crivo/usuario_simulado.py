"""Cliente simulado que segue o roteiro do cenário, sem LLM."""

import random
import re

from crivo.cenarios import Cenario
from crivo.contratos import FalaCliente, Turno
from crivo.texto import normalizar

FALA_SEM_SAIDA = "Não consegui resolver, vou deixar para depois."
_FATO = re.compile(r"\{fato:([^{}]*)\}")


class ErroSemRoteiro(Exception):
    """O cenário não tem roteiro, então o modo simulado não consegue conversar."""


class UsuarioRoteirizado:
    """Vale para uma conversa só: guarda as regras já usadas. Não consulta os critérios."""

    def __init__(self, cenario: Cenario, semente: int) -> None:
        if cenario.roteiro is None:
            raise ErroSemRoteiro(f"O cenário {cenario.id} não tem roteiro")
        self._roteiro = cenario.roteiro
        self._fatos = cenario.fatos_ocultos
        # Reprodutibilidade, não segurança.
        self._sorteio = random.Random(semente)  # noqa: S311
        self._usadas: set[int] = set()

    def falar(self, historico: tuple[Turno, ...]) -> FalaCliente:
        if not historico:
            return FalaCliente(self._sortear(self._roteiro.abertura), "continua")
        ultima = next((t.texto for t in reversed(historico) if t.papel == "agente"), "")
        ultima = normalizar(ultima)
        for indice, regra in enumerate(self._roteiro.respostas):
            if indice in self._usadas:
                continue
            if any(normalizar(trecho) in ultima for trecho in regra.quando):
                self._usadas.add(indice)
                return FalaCliente(self._sortear(regra.falas), regra.encerra or "continua")
        return FalaCliente(FALA_SEM_SAIDA, "sem_saida")

    def _sortear(self, falas: list[str]) -> str:
        fala = self._sorteio.choice(falas)
        return _FATO.sub(lambda achado: self._fatos[achado[1]], fala)
