"""Configuração, em YAML, do agente remoto, do cliente por LLM e do juiz. Não usa rede.

O que sai daqui é gravado no banco e exibido; por isso, só o nome da variável da chave é aceito.
"""

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.llm import MAIOR_INTEIRO, ParametrosLLM
from crivo.rede import LOCAIS, DestinoRecusado, Politica
from crivo.yaml_seguro import ErroYaml, ler_mapa

FORMATO = 1  # do JSON gravado
_GRAVADA = "configuração gravada"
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


@dataclass(frozen=True)
class ConfigOpenAI:
    url: str  # base, como http://127.0.0.1:11434/v1
    parametros: ParametrosLLM
    instrucoes: str | None = None
    chave_env: str | None = None


@dataclass(frozen=True)
class ConfigSimulador:
    url: str
    parametros: ParametrosLLM
    prazo: int = 120  # segundos por fala
    chave_env: str | None = None


@dataclass(frozen=True)
class ConfigJuiz:
    """Sem `chave_env`: o juiz só usa modelo da própria máquina."""

    url: str
    parametros: ParametrosLLM
    prazo: int = 120  # segundos por pedido


ConfigAgente = ConfigHttp | ConfigOpenAI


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


def _conferir_modelo(nome: str) -> str:
    if nome != nome.strip() or not nome.isprintable():
        raise ValueError("tem espaço nas pontas ou caractere invisível")
    return nome


def _conferir_instrucoes(texto: str) -> str:
    if not texto.strip() or "\0" in texto:
        raise ValueError("está vazio ou tem caractere nulo")
    return texto


_Tokens = Annotated[int, Field(ge=1, le=MAIOR_INTEIRO)]


class _ComUrl(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    url: Annotated[str, Field(max_length=2000)]

    @model_validator(mode="after")
    def _conferir_url(self) -> Self:
        try:
            _FORMA_DA_URL.conferir(self.url, com_chave=self._usa_chave())
        except DestinoRecusado as erro:
            raise ValueError(f"campo url: {erro}") from None
        return self

    def _usa_chave(self) -> bool:
        return False


class _Lida(_ComUrl):
    chave_env: Annotated[str, AfterValidator(_conferir_nome_chave)] | None = None

    def _usa_chave(self) -> bool:
        return self.chave_env is not None


class _HttpLida(_Lida):
    tipo: Literal["http"]

    def montar(self) -> ConfigHttp:
        return ConfigHttp(self.url, self.chave_env)


class _CamposLLM(_ComUrl):
    """Os mesmos campos de ParametrosLLM, que também define os valores padrão."""

    modelo: Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_conferir_modelo)]
    max_entrada: _Tokens
    max_saida: _Tokens
    contexto: _Tokens = ParametrosLLM.contexto
    temperatura: Annotated[float, Field(ge=0, le=2, allow_inf_nan=False)] = (
        ParametrosLLM.temperatura
    )
    raciocinio: Annotated[str, Field(pattern="^[a-z]{1,20}$")] | None = ParametrosLLM.raciocinio
    campo_maximo: Literal["max_completion_tokens", "max_tokens"] = ParametrosLLM.campo_maximo

    @model_validator(mode="after")
    def _conferir_contexto(self) -> Self:
        if self.max_entrada + self.max_saida > self.contexto:
            raise ValueError(
                f"campo contexto: a soma de `max_entrada` e `max_saida`, que é "
                f"{self.max_entrada + self.max_saida}, passa dele, que é {self.contexto}"
            )
        return self

    def parametros(self) -> ParametrosLLM:
        return ParametrosLLM(**{c.name: getattr(self, c.name) for c in fields(ParametrosLLM)})


class _OpenAILida(_CamposLLM, _Lida):
    tipo: Literal["openai"]
    instrucoes: (
        Annotated[str, Field(max_length=20_000), AfterValidator(_conferir_instrucoes)] | None
    ) = None

    def montar(self) -> ConfigOpenAI:
        return ConfigOpenAI(self.url, self.parametros(), self.instrucoes, self.chave_env)


class _SimuladorLida(_CamposLLM, _Lida):
    tipo: Literal["openai"]
    prazo: Annotated[int, Field(ge=1, le=600)] = ConfigSimulador.prazo

    def montar(self) -> ConfigSimulador:
        return ConfigSimulador(self.url, self.parametros(), self.prazo, self.chave_env)


class _JuizLida(_CamposLLM):
    tipo: Literal["openai"]
    # O juiz deve responder o mesmo à mesma conversa.
    temperatura: Annotated[float, Field(ge=0, le=2, allow_inf_nan=False)] = 0.0
    prazo: Annotated[int, Field(ge=1, le=600)] = ConfigJuiz.prazo

    @model_validator(mode="after")
    def _conferir_local(self) -> Self:
        if _FORMA_DA_URL.conferir(self.url).host not in LOCAIS:
            raise ValueError("campo url: o juiz só usa um modelo da própria máquina")
        if "cloud" in self.modelo.lower():
            # O Ollama local repassa esses modelos para os servidores dele.
            raise ValueError("campo modelo: o juiz não usa modelo que roda na nuvem do Ollama")
        return self

    def montar(self) -> ConfigJuiz:
        return ConfigJuiz(self.url, self.parametros(), self.prazo)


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
    "string_too_short": "não pode ficar vazio",
    "string_pattern_mismatch": "só aceita letras minúsculas sem acento, como none",
    "int_type": "deve ser um número inteiro",
    "float_type": "deve ser um número",
    "finite_number": "deve ser um número finito",
    "greater_than_equal": "deve ser no mínimo {ge}",
    "less_than_equal": "deve ser no máximo {le}",
    "literal_error": "deve ser max_completion_tokens ou max_tokens",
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
    return _carregar(caminho, {"http": _HttpLida, "openai": _OpenAILida})


def carregar_simulador(caminho: Path) -> ConfigSimulador:
    return _carregar(caminho, {"openai": _SimuladorLida})


def carregar_juiz(caminho: Path) -> ConfigJuiz:
    return _carregar(caminho, {"openai": _JuizLida})


# No arquivo, simulador e juiz são do tipo openai; aqui, têm nome próprio para não serem lidos
# como agente.
_TIPOS: dict[type[Any], str] = {
    ConfigHttp: "http",
    ConfigOpenAI: "openai",
    ConfigSimulador: "simulador",
    ConfigJuiz: "juiz",
}


def para_json(config: ConfigAgente | ConfigSimulador | ConfigJuiz) -> dict[str, Any]:
    """Forma gravada no banco. Só tem o nome da variável da chave, nunca o valor."""
    campos = asdict(config)
    campos |= campos.pop("parametros", {})
    dados = {"formato": FORMATO, "tipo": _TIPOS[type(config)], **campos}
    # Uma configuração montada em código passa pelas mesmas recusas do arquivo.
    de_json(dados)
    return dados


def de_json(dados: Mapping[str, Any]) -> ConfigAgente | ConfigSimulador | ConfigJuiz:
    campos = dict(dados)
    if campos.pop("formato", None) != FORMATO:
        raise ErroConfiguracaoAgente(f"{_GRAVADA}: esta versão do Crivo só lê o formato {FORMATO}.")
    if campos.get("tipo") == "simulador":
        return _montar(campos | {"tipo": "openai"}, {"openai": _SimuladorLida}, _GRAVADA)
    if campos.get("tipo") == "juiz":
        return _montar(campos | {"tipo": "openai"}, {"openai": _JuizLida}, _GRAVADA)
    return _montar(campos, {"http": _HttpLida, "openai": _OpenAILida}, _GRAVADA)


def descrever(config: ConfigAgente | ConfigSimulador | ConfigJuiz) -> str:
    """Uma linha para telas e para o banco."""
    if isinstance(config, ConfigHttp):
        return f"http {config.url}"
    return f"openai {config.url} {config.parametros.modelo}"
