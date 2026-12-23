"""Monta, a partir da configuração, quem conversa: o agente e o cliente simulado por LLM."""

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import SecretStr

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.agentes_remotos import criar_agente_remoto
from crivo.cenarios import Cenario
from crivo.config import ErroConfiguracao, ler_chave
from crivo.config_remota import (
    ConfigAgente,
    ConfigHttp,
    ConfigSimulador,
    de_json,
    descrever,
    para_json,
)
from crivo.contratos import AgenteTestado, ComUso, FalaInvalida, Medidor, Uso
from crivo.dados_pessoais import mascarar_texto
from crivo.isolamento import AgenteIsolado
from crivo.llm import ClienteLLM
from crivo.precos import PerfilChamada, TabelaPrecos, conferir_declaracao
from crivo.rede import ErroRede, Politica, conferir_ligacao
from crivo.usuario_llm import VERSAO_PROMPT, UsuarioLLM
from crivo.verificador_simulador import VERSAO as VERSAO_VERIFICADOR

if TYPE_CHECKING:
    from crivo.banco.modelos import PapelChamada

CLIENTE = "cliente simulado"
_VERSOES = {"versao_prompt": VERSAO_PROMPT, "versao_verificador": VERSAO_VERIFICADOR}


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


def criar_agente(
    referencia: str,
    config: ConfigAgente | None,
    tempo_turno: int,
    fabrica: FabricaAgente,
    politica: Politica,
) -> AgenteGerenciado:
    if config is None:
        return fabrica(referencia, tempo_turno)
    return criar_agente_remoto(config, politica=politica, tempo_turno=tempo_turno)


def conferir_acesso(
    config: ConfigAgente | ConfigSimulador, politica: Politica, papel: str
) -> SecretStr | None:
    """Confere se o destino é permitido e lê a chave, sem usar rede.

    Vale também na retomada: a lista de servidores e as chaves são as do ambiente atual.
    """
    try:
        politica.conferir(config.url, com_chave=config.chave_env is not None)
        return None if config.chave_env is None else ler_chave(config.chave_env)
    except (ErroRede, ErroConfiguracao) as erro:
        mensagem = f"O {papel} ({descrever(config)}) não pode ser usado: {erro}"
    raise ErroConfiguracaoAgente(mensagem)


def com_maximos(
    config: ConfigAgente, max_entrada: int | None, max_saida: int | None
) -> ConfigAgente:
    """Configuração com os máximos declarados para o lado, que valem mais que os do arquivo."""
    if isinstance(config, ConfigHttp):
        return config
    parametros = config.parametros
    nova = replace(
        config,
        parametros=replace(
            parametros,
            max_entrada=parametros.max_entrada if max_entrada is None else max_entrada,
            max_saida=parametros.max_saida if max_saida is None else max_saida,
        ),
    )
    de_json(para_json(nova))  # os máximos novos ainda precisam caber no contexto
    return nova


@dataclass(frozen=True)
class Simulador:
    """Cliente por LLM já conferido, pronto para criar um usuário por conversa."""

    config: ConfigSimulador
    chave: SecretStr | None
    politica: Politica
    perfil: PerfilChamada

    @classmethod
    def conferir(
        cls,
        config: ConfigSimulador,
        *,
        politica: Politica,
        tabela: TabelaPrecos | None,
        teto: Decimal | None,
    ) -> "Simulador":
        """Não usa rede. O modelo sempre precisa de preço, mesmo que seja zero."""
        chave = conferir_acesso(config, politica, CLIENTE)
        perfil = conferir_declaracao(
            modelo=config.parametros.modelo,
            max_entrada=config.parametros.max_entrada,
            max_saida=config.parametros.max_saida,
            tabela=tabela,
            teto=teto,
            papel=CLIENTE,
        )
        return cls(config, chave, politica, perfil)

    def conferir_ligacao(self) -> None:
        try:
            conferir_ligacao(self.politica.conferir(self.config.url), politica=self.politica)
        except ErroRede as erro:
            mensagem = f"O {CLIENTE} ({descrever(self.config)}) não pode ser usado: {erro}"
        else:
            return
        raise ErroConfiguracaoAgente(mensagem)

    def criar_usuario(self, cenario: Cenario, semente: int, corte: threading.Event) -> UsuarioLLM:
        cliente = ClienteLLM(
            self.politica.conferir(self.config.url, com_chave=self.chave is not None),
            self.config.parametros,
            politica=self.politica,
            prazo=self.config.prazo,
            chave=self.chave,
            corte=corte,
        )
        return UsuarioLLM(cenario, semente, cliente)


def simulador_para_json(config: ConfigSimulador) -> dict[str, Any]:
    """Com as versões do prompt e do verificador: conversas de versões diferentes não se somam."""
    return para_json(config) | _VERSOES


def simulador_de_json(dados: Mapping[str, Any]) -> ConfigSimulador | None:
    """None se a execução foi criada com outra versão do prompt ou do verificador."""
    campos = dict(dados)
    versoes = {nome: campos.pop(nome, None) for nome in _VERSOES}
    return de_json(campos) if versoes == _VERSOES else None


class MedidorProtegido:
    """Mascara o nome de modelo informado por quem respondeu, que é gravado a cada chamada.

    Ele não passa por `proteger`: vai ao banco antes de a conversa terminar, e fica lá mesmo que
    ela seja interrompida. Nome que está na tabela de preços é do usuário e não muda.
    """

    def __init__(self, medidor: Medidor, tabela: TabelaPrecos | None) -> None:
        self._medidor = medidor
        self._modelos = tabela.modelos if tabela else {}

    def medir[T: ComUso](self, papel: "PapelChamada", turno: int, chamada: Callable[[], T]) -> T:
        def chamar() -> T:
            try:
                resposta = chamada()
            except FalaInvalida as falha:
                falha.uso = self._proteger(falha.uso)
                raise
            uso = self._proteger(resposta.uso)
            return resposta if uso is resposta.uso else replace(resposta, uso=uso)

        return self._medidor.medir(papel, turno, chamar)

    def _proteger(self, uso: Uso | None) -> Uso | None:
        if uso is None or uso.modelo is None or uso.modelo in self._modelos:
            return uso
        modelo = mascarar_texto(uso.modelo)
        return uso if modelo == uso.modelo else replace(uso, modelo=modelo)
