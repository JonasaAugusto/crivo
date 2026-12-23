"""Monta, a partir da configuração, quem conversa: agente remoto e cliente simulado por LLM."""

import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from pydantic import SecretStr

from crivo.adaptadores import ErroConfiguracaoAgente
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
from crivo.llm import ClienteLLM
from crivo.precos import PerfilChamada, TabelaPrecos, conferir_declaracao
from crivo.rede import ErroRede, Politica, conferir_ligacao
from crivo.usuario_llm import VERSAO_PROMPT, UsuarioLLM
from crivo.verificador_simulador import VERSAO as VERSAO_VERIFICADOR

CLIENTE = "cliente simulado"
_VERSOES = {"versao_prompt": VERSAO_PROMPT, "versao_verificador": VERSAO_VERIFICADOR}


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
