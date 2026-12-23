"""Configuração, em YAML, do agente remoto. Não usa rede.

O que sai daqui é gravado no banco e exibido; por isso, só o nome da variável da chave é aceito.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.rede import DestinoRecusado, Politica
from crivo.yaml_seguro import ErroYaml, ler_mapa

_SEGREDOS = {
    *("apikey", "authorization", "autorizacao", "bearer", "chave", "chaveapi", "key", "password"),
    *("secret", "segredo", "senha", "token"),
}
_USE_CHAVE_ENV = (
    "a chave não pode ficar no arquivo. Guarde-a em uma variável CRIVO_CHAVE_* e informe só o "
    "nome dela em `chave_env`"
)


@dataclass(frozen=True)
class ConfigHttp:
    url: str
    chave_env: str | None = None


ConfigAgente = ConfigHttp


class _TodosOsServidores(frozenset[tuple[str, int]]):
    """Aqui só a forma da URL é conferida; a lista de servidores permitidos vale ao conectar."""

    def __contains__(self, _: object) -> bool:
        return True


_FORMA_DA_URL = Politica(_TodosOsServidores())


def _conferir_nome_chave(nome: str) -> str:
    if not re.fullmatch(r"CRIVO_CHAVE_[A-Z0-9_]+", nome):
        # Sem repetir o valor: pode ser a própria chave, colada no lugar errado.
        raise ValueError(
            "deve ser o nome de uma variável, começando com CRIVO_CHAVE_ e só com letras "
            "maiúsculas sem acento, números e _; não escreva a chave aqui"
        )
    return nome


class _Lida(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    url: Annotated[str, Field(max_length=2000)]
    chave_env: Annotated[str, AfterValidator(_conferir_nome_chave)] | None = None

    @model_validator(mode="after")
    def _conferir_url(self) -> Self:
        try:
            _FORMA_DA_URL.conferir(self.url, com_chave=self.chave_env is not None)
        except DestinoRecusado as erro:
            raise ValueError(f"campo url: {erro}") from None
        return self


class _HttpLida(_Lida):
    tipo: Literal["http"]

    def montar(self) -> ConfigHttp:
        return ConfigHttp(self.url, self.chave_env)


def _montar(dados: Mapping[Any, Any], modelos: Mapping[str, type[Any]], origem: str) -> Any:
    problemas = [
        f"campo {_mostrar(nome)}: {_USE_CHAVE_ENV}"
        for nome in dados
        if re.sub(r"[^a-z]", "", str(nome).lower()) in _SEGREDOS
    ]
    tipo = dados.get("tipo")
    modelo = modelos.get(tipo) if isinstance(tipo, str) else None
    if modelo is None:
        problemas.append(f"campo tipo: deve ser {' ou '.join(modelos)}")
    if not problemas:
        try:
            return modelo.model_validate(dict(dados)).montar()
        except ValidationError as erro:
            problemas = [_traduzir(e) for e in erro.errors(include_input=False)]
    # Fora do except: o erro do Pydantic guarda os valores recebidos.
    linhas = "\n".join(f"  {problema}" for problema in problemas)
    raise ErroConfiguracaoAgente(f"{origem}:\n{linhas}")


_MENSAGENS = {
    "invalid_key": "o nome do campo precisa ser um texto",
    "missing": "campo obrigatório ausente",
    "extra_forbidden": "campo desconhecido",
    "string_type": "deve ser um texto; use aspas",
    "string_too_long": "passa de {max_length} caracteres",
    "literal_error": "deve ser um destes: {expected}",
}


def _traduzir(erro: Any) -> str:
    """Nunca repete o valor recebido: ele pode ser um segredo no campo errado."""
    contexto = erro.get("ctx", {})
    if erro["type"] == "value_error":
        mensagem = str(contexto["error"])
        if not erro["loc"]:  # regra entre campos, que já diz quais são
            return mensagem
    else:
        mensagem = _MENSAGENS.get(erro["type"], "valor não aceito").format(**contexto)
    return f"campo {_mostrar(erro['loc'][0])}: {mensagem}"


def _mostrar(nome: Any) -> str:
    texto = str(nome)[:40]
    return texto if texto.isprintable() else ascii(texto)


def _carregar(caminho: Path, modelos: Mapping[str, type[Any]]) -> Any:
    try:
        dados = ler_mapa(caminho)
    except ErroYaml as erro:
        raise ErroConfiguracaoAgente(f"{caminho}: {erro}") from None
    return _montar(dados, modelos, str(caminho))


def carregar_agente_remoto(caminho: Path) -> ConfigAgente:
    return _carregar(caminho, {"http": _HttpLida})
