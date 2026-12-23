"""Configuração lida do ambiente ou do arquivo .env."""

import os
import re
from pathlib import Path
from typing import Self

from dotenv import dotenv_values
from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict


class ErroConfiguracao(Exception):
    pass


class Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CRIVO_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    banco_url: SecretStr
    hosts_permitidos: str = ""  # "host:porta" separados por vírgula, além da própria máquina

    @classmethod
    def carregar(cls, *arquivos: Path) -> Self:
        """Lê a configuração. Sem `arquivos`, usa o .env da pasta atual."""
        opcoes = {"_env_file": arquivos} if arquivos else {}
        try:
            return cls(**opcoes)
        except ValidationError:
            # Sem encadear: o erro do Pydantic mostra os valores recebidos.
            raise ErroConfiguracao(
                "CRIVO_BANCO_URL não está definida. Copie .env.example para .env "
                "ou defina a variável no ambiente."
            ) from None


def ler_chave(nome: str) -> SecretStr:
    """Lê uma chave de API do ambiente ou, se não estiver lá, do .env da pasta atual.

    Só nomes CRIVO_CHAVE_* são aceitos: um YAML recebido de outra pessoa não consegue apontar
    para outro segredo do ambiente.
    """
    if not re.fullmatch(r"CRIVO_CHAVE_[A-Z0-9_]+", nome):
        # Sem repetir o nome: pode ser a própria chave, colada no lugar errado.
        raise ErroConfiguracao(
            "o nome da variável da chave precisa começar com CRIVO_CHAVE_ e ter só letras "
            "maiúsculas sem acento, números e _. Informe o nome da variável, e não a chave."
        )
    valor = os.environ.get(nome) or _ler_do_arquivo(nome)
    if not valor:
        raise ErroConfiguracao(f"{nome} não está definida no ambiente nem no arquivo .env.")
    if not chave_valida(valor):
        raise ErroConfiguracao(
            f"{nome} tem espaço, quebra de linha ou caractere que não cabe em uma chave de API."
        )
    return SecretStr(valor)


def chave_valida(valor: str) -> bool:
    """Diz se o valor cabe no cabeçalho HTTP: só ASCII visível, sem espaço."""
    return re.fullmatch(r"[!-~]+", valor) is not None


def _ler_do_arquivo(nome: str) -> str | None:
    try:
        # Sem interpolação: um ${...} dentro da chave faz parte dela.
        return dotenv_values(".env", interpolate=False, encoding="utf-8").get(nome)
    except (OSError, UnicodeDecodeError):
        pass
    # Fora do except: o erro original guarda o conteúdo do arquivo.
    raise ErroConfiguracao("não foi possível ler o arquivo .env. Salve-o em UTF-8.")
