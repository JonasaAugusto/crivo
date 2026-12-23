"""Monta, a partir da configuração, quem conversa: agente remoto e cliente simulado por LLM."""

from dataclasses import replace

from pydantic import SecretStr

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.config import ErroConfiguracao, ler_chave
from crivo.config_remota import (
    ConfigAgente,
    ConfigHttp,
    ConfigSimulador,
    de_json,
    descrever,
    para_json,
)
from crivo.rede import ErroRede, Politica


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
