"""Configuração lida do ambiente ou do arquivo .env."""

from pathlib import Path
from typing import Self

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
