"""Caminho único de toda chamada a agente, cliente simulado e juiz: reservar, executar, acertar."""

import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from decimal import Decimal
from typing import Literal

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crivo.banco.fila import TarefaPerdida, TarefaRetirada
from crivo.banco.modelos import PapelChamada
from crivo.banco.orcamento import Reserva, espaco_definitivamente_esgotado, liquidar, reservar
from crivo.contratos import ComUso, FalaInvalida, PararConversa, Uso
from crivo.precos import PerfilChamada, TabelaPrecos, calcular_custo

_INTERVALO_ESPERA = 0.05


class TetoAtingido(PararConversa):
    """O pior caso da próxima chamada não cabe mais no teto."""


class LimiteDeclaradoExcedido(PararConversa):
    """O custo real passou da reserva, então o máximo de tokens declarado não era verdadeiro."""


class FalhaDoMotor(PararConversa):
    """O próprio Crivo falhou ao medir a chamada."""


def _desde(inicio: float) -> int:
    return round((time.monotonic() - inicio) * 1000)


class MedidorBanco:
    """Mede as chamadas de uma conversa. Nenhuma transação fica aberta durante a chamada.

    `perfis` precisa ter todos os papéis usados. `parar` interrompe quem espera espaço no teto e
    impede chamadas novas; não corta a que está em andamento.
    """

    def __init__(
        self,
        motor: Engine,
        tarefa: TarefaRetirada,
        perfis: Mapping[PapelChamada, PerfilChamada],
        tabela: TabelaPrecos | None,
        parar: threading.Event,
    ) -> None:
        self._motor = motor
        self._tarefa = tarefa
        self._perfis = perfis
        self._tabela = tabela
        self._parar = parar
        # Calculado aqui: um perfil incompleto falha antes da conversa, e não como erro do agente.
        self._maximos = {papel: perfil.pior_caso() for papel, perfil in perfis.items()}

    def medir[T: ComUso](self, papel: PapelChamada, turno: int, chamada: Callable[[], T]) -> T:
        perfil = self._perfis.get(papel)
        if perfil is None:
            raise FalhaDoMotor(f"O papel {papel} não tem perfil de custo definido.")
        reserva = self._reservar(papel, turno, perfil)
        inicio = time.monotonic()
        try:
            resposta = chamada()
        except FalaInvalida as falha:
            # O LLM respondeu, e o provedor cobra também a resposta recusada.
            latencia_ms = _desde(inicio)
            custo = self._calcular(perfil, falha.uso)
            self._acertar(reserva, "falhou", falha.uso, custo, latencia_ms)
            self._conferir_maximo(papel, perfil, reserva, custo)
            raise
        except Exception:
            self._acertar(reserva, "falhou", None, None, _desde(inicio))
            raise
        except BaseException:
            # Ctrl+C: se o acerto falhar, a reserva será absorvida na retomada.
            with suppress(FalhaDoMotor):
                self._acertar(reserva, "falhou", None, None, _desde(inicio))
            raise
        latencia_ms = _desde(inicio)
        custo = self._calcular(perfil, resposta.uso)
        self._acertar(reserva, "concluida", resposta.uso, custo, latencia_ms)
        self._conferir_maximo(papel, perfil, reserva, custo)
        return resposta

    def _conferir_maximo(
        self, papel: PapelChamada, perfil: PerfilChamada, reserva: Reserva, custo: Decimal | None
    ) -> None:
        # Sem modelo declarado não há promessa a conferir, nem teto.
        if perfil.modelo is not None and custo is not None and custo > reserva.maximo:
            raise LimiteDeclaradoExcedido(
                f"Uma chamada do papel {papel} custou {custo:f}, acima do pior caso declarado de "
                f"{reserva.maximo:f}. O valor real foi registrado. Corrija o modelo ou os máximos "
                "de tokens antes de continuar."
            )

    def _reservar(self, papel: PapelChamada, turno: int, perfil: PerfilChamada) -> Reserva:
        maximo = self._maximos[papel]
        while not self._parar.is_set():
            with self._transacao("reservar o custo da chamada") as sessao:
                reserva = reservar(
                    sessao,
                    self._tarefa,
                    papel=papel,
                    turno=turno,
                    modelo=perfil.modelo,
                    maximo=maximo,
                )
                esgotado = reserva is None and espaco_definitivamente_esgotado(
                    sessao, self._tarefa.execucao_id, maximo
                )
            if reserva is not None:
                return reserva
            if esgotado:
                raise TetoAtingido(
                    f"O gasto somado ao pior caso da próxima chamada ({maximo:f}) passa do teto."
                )
            # Outras reservas ocupam o espaço. Quem espera não segura nenhuma, e não há impasse.
            self._parar.wait(_INTERVALO_ESPERA)
        raise PararConversa("A execução está sendo interrompida.")

    def _acertar(
        self,
        reserva: Reserva,
        estado: Literal["concluida", "falhou"],
        uso: Uso | None,
        custo: Decimal | None,
        latencia_ms: int,
    ) -> None:
        with self._transacao("registrar o custo da chamada") as sessao:
            liquidar(
                sessao,
                self._tarefa,
                reserva,
                estado=estado,
                uso=uso,
                custo=custo,
                latencia_ms=latencia_ms,
            )

    def _calcular(self, perfil: PerfilChamada, uso: Uso | None) -> Decimal | None:
        """None é custo desconhecido, nunca zero."""
        if uso is None or uso.tokens_entrada is None or uso.tokens_saida is None:
            return None
        if uso.modelo is None or uso.modelo == perfil.modelo:
            preco = perfil.preco
        else:
            preco = self._tabela.modelos.get(uso.modelo) if self._tabela else None
        if preco is None:
            return None
        return calcular_custo(preco, uso.tokens_entrada, uso.tokens_saida)

    @contextmanager
    def _transacao(self, acao: str) -> Iterator[Session]:
        try:
            with Session(self._motor) as sessao, sessao.begin():
                yield sessao
        except SQLAlchemyError as erro:
            # Sem o texto nem o encadeamento do original, que podem ter dados da conexão.
            raise FalhaDoMotor(f"O banco falhou ao {acao} ({type(erro).__name__}).") from None
        except TarefaPerdida as erro:
            raise FalhaDoMotor(str(erro)) from erro
